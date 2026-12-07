"""`GET /api/coa/authorize` — the console's session decides whether a data-pages request
reaches COA's entry, and whose token it carries."""

from __future__ import annotations

import json
import logging
import re
import socket
import threading
import time
from datetime import UTC, datetime, timedelta

import jwt
import pytest

from app.core.config import Settings, get_settings
from app.core.db import SessionLocal
from app.core.errors import AppError
from app.models.ledger import OidcSession, User
from app.services import coa_delegation, data_pages, identity_provider, oidc
from tests import oidc_fakes
from tests.coa_delegation.conftest import ADA, BOB, console, oidc_rows, signed_in, sso
from tests.oidc_fakes import CONSOLE

SCOPE = "coa-console"
AUDIENCE = identity_provider.KeycloakProvider.CONSOLE_AUDIENCE
NGINX = {data_pages.SUBREQUEST_HEADER: data_pages.SUBREQUEST_VALUE, "X-Original-Method": "GET"}
PATH = "/api/coa/authorize"
# the real call to the token endpoint (every test here runs with the fake one installed)
REAL_TOKEN_POST = oidc._token_post


@pytest.fixture(autouse=True)
def data_pages_on(provider):
    """A deployment with data pages: the provider knows the scope the console asks for by
    default."""
    assert get_settings().coa_console_scope == SCOPE
    provider.scope_audiences = {SCOPE: AUDIENCE}
    provider.sign_in_scopes_matter = True
    data_pages.reset_cache()
    yield
    data_pages.reset_cache()


def ask(client, method: str = "GET", **headers):
    """nginx's subrequest for a request of `method` carrying `headers`."""
    return client.get(PATH, headers={**NGINX, "X-Original-Method": method, **headers})


def refused(response, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    assert response.json()["code"] == code
    assert response.headers[data_pages.REFUSAL_HEADER] == code
    assert data_pages.AUTHORIZATION_HEADER not in response.headers


def token_of(response) -> str:
    assert response.status_code == 204, response.text
    scheme, _, token = response.headers[data_pages.AUTHORIZATION_HEADER].partition(" ")
    assert scheme == "Bearer" and token
    return token


def claims_of(provider, token: str) -> dict:
    """The token as COA's entry verifies it: signature, issuer, the console audience."""
    return jwt.decode(token, provider.key.public_key(), algorithms=["RS256"],
                      audience=AUDIENCE, issuer=oidc_fakes.ISSUER)


def live(client) -> bool:
    return client.get("/api/auth/status").json()["authenticated"] is True


def patch_user(user_id: str, **fields) -> None:
    db = SessionLocal()
    try:
        row = db.get(User, user_id)
        for name, value in fields.items():
            setattr(row, name, value)
        db.commit()
    finally:
        db.close()


# ─── the answer nginx forwards with ────────────────────────────────────────────


def test_a_signed_in_user_gets_their_own_token_for_the_entry(browser, provider, admin):
    user = signed_in(browser, provider, admin)
    assert provider.last_authorization["scope"] == f"openid email profile {SCOPE}"
    response = ask(browser)
    claims = claims_of(provider, token_of(response))
    assert claims["sub"] == ADA["sub"] == user.idp_subject
    assert claims["azp"] == oidc_fakes.CLIENT_ID
    assert response.content == b""
    assert response.headers["cache-control"] == "no-store"
    # asked for with the console's scope — and that is the whole difference to a turn
    assert provider.refreshes[-1]["scope"] == f"openid email profile {SCOPE}"


def test_each_user_gets_their_own_token_and_never_the_others(app, provider, admin):
    with console(app) as hers, console(app) as his:
        signed_in(hers, provider, admin, ADA)
        signed_in(his, provider, admin, BOB)
        first = claims_of(provider, token_of(ask(hers)))["sub"]
        second = claims_of(provider, token_of(ask(his)))["sub"]
        again = claims_of(provider, token_of(ask(hers)))["sub"]
    assert (first, second, again) == (ADA["sub"], BOB["sub"], ADA["sub"])


def test_the_answer_names_the_account_however_many_sessions_it_has(
        app, provider, admin, monkeypatch):
    """nginx counts what is in flight by this header: one person is one,
    signed in twice or not; nobody else is them; a refusal names nobody."""
    with console(app) as hers, console(app) as hers_again, console(app) as his:
        ada = signed_in(hers, provider, admin, ADA)
        now = time.time
        with monkeypatch.context() as later:   # (a cookie names the second it ends at)
            later.setattr(time, "time", lambda: now() + 5)
            assert sso(hers_again, provider, **ADA).headers["location"] == "/"
        bob = signed_in(his, provider, admin, BOB)
        assert hers.cookies["launchpad_session"] != hers_again.cookies["launchpad_session"]
        named = [ask(client).headers[data_pages.USER_HEADER]
                 for client in (hers, hers_again, his)]
        assert named == [ada.id, ada.id, bob.id] and ada.id != bob.id
        assert data_pages.USER_HEADER not in ask(admin).headers
        assert data_pages.USER_HEADER not in ask(his, "POST", **{"X-Launchpad-Data": "0"}).headers
        assert data_pages.USER_HEADER not in ask(his, Origin="https://elsewhere.example").headers


def test_the_turns_token_never_carries_the_console_audience(browser, provider, admin):
    """The same sign-in, the other use: an Agent's runtime must not hold a token COA's
    entry accepts — also after the console's token has been traded."""
    user = signed_in(browser, provider, admin)
    token_of(ask(browser))
    turn = coa_delegation.user_token(user.id)
    claims = jwt.decode(turn.token, options={"verify_signature": False})
    assert claims["aud"] == oidc_fakes.DELEGATED_AUDIENCE
    assert SCOPE not in claims["scope"].split()


# ─── who is refused, and that nothing is traded for them ───────────────────────


def test_without_a_console_session_there_is_no_token(browser, provider):
    response = ask(browser)
    assert response.status_code == 401
    assert response.json()["code"] == "auth.required"
    assert data_pages.AUTHORIZATION_HEADER not in response.headers
    assert provider.refreshes == []


def test_an_account_waiting_for_approval_has_no_token(browser, provider):
    """Signed in at the provider, known to the console, not approved: the provider would
    issue this person a token — the console's session decides, and there is none."""
    assert "auth.account_pending" in sso(browser, provider, **ADA).headers["location"]
    assert ask(browser).status_code == 401
    assert data_pages.AUTHORIZATION_HEADER not in ask(browser).headers
    assert provider.refreshes == []


def test_a_disabled_account_is_refused_at_once(browser, provider, admin):
    user = signed_in(browser, provider, admin)
    token_of(ask(browser))  # a token is cached for this session
    assert admin.patch(f"/api/users/{user.id}", json={"status": "disabled"}).status_code == 200
    traded = len(provider.refreshes)
    response = ask(browser)
    assert response.status_code == 401
    assert data_pages.AUTHORIZATION_HEADER not in response.headers
    assert len(provider.refreshes) == traded


def test_an_expired_account_is_refused_at_once(browser, provider, admin):
    user = signed_in(browser, provider, admin)
    token_of(ask(browser))
    patch_user(user.id, expires_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1))
    response = ask(browser)
    assert response.status_code == 401
    assert data_pages.AUTHORIZATION_HEADER not in response.headers


def test_signing_out_ends_the_data_pages_at_once(browser, provider, admin):
    signed_in(browser, provider, admin)
    token_of(ask(browser))
    cookie = browser.cookies.get("launchpad_session")
    assert browser.post("/api/auth/logout").status_code == 200
    # the browser dropped the cookie; a copy of it is no better
    assert ask(browser).status_code == 401
    replayed = ask(browser, Cookie=f"launchpad_session={cookie}")
    assert replayed.status_code == 401
    assert data_pages.AUTHORIZATION_HEADER not in replayed.headers


def test_the_built_in_administrator_cannot_use_the_data_pages(admin, provider, browser):
    """It has no identity at the provider: any token would be somebody else's — also while
    a real person is signed in elsewhere and has a token cached."""
    signed_in(browser, provider, admin)
    token_of(ask(browser))
    traded = len(provider.refreshes)
    response = ask(admin)
    refused(response, 403, data_pages.CODE_NO_IDENTITY)
    assert "built-in administrator" in response.json()["message"]
    assert len(provider.refreshes) == traded


# ─── only nginx may ask ────────────────────────────────────────────────────────


@pytest.mark.parametrize("headers", [
    {}, {data_pages.SUBREQUEST_HEADER: "1"}, {data_pages.SUBREQUEST_HEADER: ""},
    {"X-Original-Method": "GET"},
])
def test_a_browser_asking_directly_finds_nothing(browser, provider, admin, headers):
    signed_in(browser, provider, admin)
    response = browser.get(PATH, headers=headers)
    assert response.status_code == 404
    assert data_pages.AUTHORIZATION_HEADER not in response.headers
    assert provider.refreshes == []


def test_the_route_is_for_signed_in_accounts_and_belongs_to_no_workspace():
    from app.core.route_policy import MEMBER, ROUTE_POLICY, WORKSPACE_EXEMPT

    assert ROUTE_POLICY[("GET", PATH)] == MEMBER   # never PUBLIC: it answers with a token
    assert ("GET", PATH) in WORKSPACE_EXEMPT       # nginx names no workspace when it asks


def test_without_the_setting_there_are_no_data_pages(browser, provider, admin, monkeypatch):
    monkeypatch.setattr(get_settings(), "coa_console_scope", "")
    signed_in(browser, provider, admin)
    assert provider.last_authorization["scope"] == oidc.SCOPES  # nothing extra is asked for
    assert ask(browser).status_code == 404
    assert provider.refreshes == []


@pytest.mark.parametrize("value", ["coa console", "openid coa-console", "Coa", "a" * 65, "-x"])
def test_the_setting_is_one_scope_name(value):
    with pytest.raises(ValueError, match="coa_console_scope"):
        Settings(env_name="t1", coa_console_scope=value)


# ─── requests another site makes with the user's cookie ────────────────────────


@pytest.mark.parametrize("headers", [
    {"Sec-Fetch-Site": "cross-site"},
    {"Sec-Fetch-Site": "same-site"},  # another port of the console's address
    {"Sec-Fetch-Site": "none"},  # typed into the address bar, or a link in a mail
    {"Origin": "https://evil.example"},
    {"Origin": f"{CONSOLE}:8443"},
    {"Origin": "null"},
    {"Sec-Fetch-Site": "same-origin", "Origin": "https://evil.example"},
    {"Origin": CONSOLE, "Sec-Fetch-Site": "cross-site"},
])
def test_a_request_from_elsewhere_is_refused(browser, provider, admin, headers):
    signed_in(browser, provider, admin)
    refused(ask(browser, **headers), 403, data_pages.CODE_CROSS_SITE)
    assert provider.refreshes == []


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "OPTIONS", "", "get "])
def test_a_request_that_changes_something_needs_the_header_a_form_cannot_add(
        browser, provider, admin, method):
    signed_in(browser, provider, admin)
    refused(ask(browser, method), 403, data_pages.CODE_CROSS_SITE)
    refused(ask(browser, method, **{data_pages.ANTI_FORGERY_HEADER: "true"}), 403,
            data_pages.CODE_CROSS_SITE)
    assert provider.refreshes == []
    token_of(ask(browser, method, **{data_pages.ANTI_FORGERY_HEADER: "1"}))


@pytest.mark.parametrize("headers", [
    {}, {"Sec-Fetch-Site": "same-origin"}, {"Origin": CONSOLE},
    {"Sec-Fetch-Site": "same-origin", "Origin": CONSOLE},
])
@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_the_consoles_own_reads_pass(browser, provider, admin, headers, method):
    signed_in(browser, provider, admin)
    token_of(ask(browser, method, **headers))


def test_a_missing_original_method_is_not_taken_for_a_read(browser, provider, admin):
    signed_in(browser, provider, admin)
    response = browser.get(PATH, headers={
        data_pages.SUBREQUEST_HEADER: data_pages.SUBREQUEST_VALUE})
    refused(response, 403, data_pages.CODE_CROSS_SITE)


# ─── the token is kept in memory, per session, and renewed in time ─────────────


def test_requests_of_one_session_share_a_token_until_two_minutes_before_it_ends(
        browser, provider, admin, monkeypatch):
    signed_in(browser, provider, admin)
    clock = [1000.0]
    monkeypatch.setattr(data_pages.time, "monotonic", lambda: clock[0])
    first = token_of(ask(browser))
    clock[0] += oidc_fakes.ACCESS_TOKEN_LIFESPAN_S - data_pages.RENEW_BEFORE_S - 1
    assert token_of(ask(browser)) == first
    assert len(provider.refreshes) == 1
    clock[0] += 1
    renewed = token_of(ask(browser))
    assert renewed != first and len(provider.refreshes) == 2
    assert token_of(ask(browser)) == renewed


def test_a_token_too_short_to_share_is_not_kept(browser, provider, admin, monkeypatch):
    signed_in(browser, provider, admin)
    monkeypatch.setattr(oidc_fakes, "ACCESS_TOKEN_LIFESPAN_S", data_pages.RENEW_BEFORE_S)
    token_of(ask(browser))
    token_of(ask(browser))
    assert len(provider.refreshes) == 2


def test_a_new_sign_in_never_gets_the_token_of_the_session_before(browser, provider, admin):
    signed_in(browser, provider, admin)
    before = token_of(ask(browser))
    assert browser.post("/api/auth/logout").status_code == 200
    assert sso(browser, provider, **ADA).headers["location"] == "/"
    assert token_of(ask(browser)) != before
    assert [len(key) for key in data_pages._CACHE] == [2] and len(data_pages._CACHE) == 1


def test_the_cache_does_not_grow_without_bound(browser, provider, admin, monkeypatch):
    signed_in(browser, provider, admin)
    monkeypatch.setattr(data_pages, "_MAX_CACHED", 0)
    token_of(ask(browser))
    assert data_pages._CACHE == {}


# ─── the provider's answers ────────────────────────────────────────────────────


def test_a_sign_in_older_than_the_setting_is_asked_to_sign_in_again_and_keeps_its_session(
        browser, provider, admin, monkeypatch):
    """The provider answers such a refresh 200 — without the scope (measured on Keycloak
    26). Nobody is signed out for it and the refresh token stays: the turns still work."""
    monkeypatch.setattr(get_settings(), "coa_console_scope", "")
    user = signed_in(browser, provider, admin)
    monkeypatch.setattr(get_settings(), "coa_console_scope", SCOPE)
    response = ask(browser)
    refused(response, 401, "auth.sign_in_again")
    assert "older" in response.json()["message"]
    assert live(browser) and oidc_rows(user.id)[0].refresh_token
    assert coa_delegation.user_token(user.id) is not None
    assert sso(browser, provider, **ADA).headers["location"] == "/"
    token_of(ask(browser))


def test_a_provider_that_does_not_offer_the_scope_still_signs_people_in(
        browser, provider, admin, caplog):
    """A console updated before its provider: asking for a scope the provider does not know
    would refuse EVERY sign-in (`invalid_scope`). It is not asked for; the data pages say
    that an administrator has something to do, and nobody is told to sign in again."""
    caplog.set_level(logging.INFO)
    provider.scope_audiences = {}
    user = signed_in(browser, provider, admin)
    assert provider.last_authorization["scope"] == oidc.SCOPES
    assert "does not list the scope coa-console" in caplog.text
    refused(ask(browser), 503, "coa.delegation_misconfigured")
    assert live(browser) and oidc_rows(user.id)[0].refresh_token
    # the provider gains the scope: the next sign-in asks for it, the old one is told so
    provider.scope_audiences = {SCOPE: AUDIENCE}
    oidc.reset_cache()
    refused(ask(browser), 401, "auth.sign_in_again")
    assert sso(browser, provider, **ADA).headers["location"] == "/"
    assert provider.last_authorization["scope"] == f"openid email profile {SCOPE}"
    token_of(ask(browser))


@pytest.mark.parametrize("listed", [None, "coa-console", ["coa-console-x"], [1, None]])
def test_metadata_that_does_not_list_the_scope_as_such_is_not_trusted_to_have_it(
        browser, provider, admin, listed):
    provider.discovery_overrides = {"scopes_supported": listed}
    signed_in(browser, provider, admin)
    assert provider.last_authorization["scope"] == oidc.SCOPES


def test_a_person_the_provider_turned_away_loses_the_console_session_too(
        browser, provider, admin):
    signed_in(browser, provider, admin)
    provider.ended.add(ADA["sid"])
    refused(ask(browser), 401, "auth.sign_in_again")
    assert not live(browser)


def test_a_provider_that_cannot_be_asked_is_503_and_nobody_is_signed_out(
        browser, provider, admin, monkeypatch):
    signed_in(browser, provider, admin)
    clock = [1000.0]
    monkeypatch.setattr(data_pages.time, "monotonic", lambda: clock[0])
    provider.down = True
    refused(ask(browser), 503, data_pages.CODE_UNAVAILABLE)
    provider.down = False
    assert live(browser)
    clock[0] += data_pages.RETRY_AFTER_FAILURE_S
    token_of(ask(browser))


# ─── a provider that hangs does not take the console with it ───────


def test_after_a_failure_nobody_asks_the_provider_again_for_a_few_seconds(
        app, browser, provider, admin, monkeypatch):
    signed_in(browser, provider, admin)
    with console(app) as other:
        signed_in(other, provider, admin, BOB)
        clock = [1000.0]
        monkeypatch.setattr(data_pages.time, "monotonic", lambda: clock[0])
        provider.down = True
        refused(ask(browser), 503, data_pages.CODE_UNAVAILABLE)
        asked = len(provider.refreshes)
        assert asked == 1
        provider.down = False  # it is back — nobody knows yet, and nobody asks
        clock[0] += data_pages.RETRY_AFTER_FAILURE_S - 0.01
        refused(ask(browser), 503, data_pages.CODE_UNAVAILABLE)
        refused(ask(other), 503, data_pages.CODE_UNAVAILABLE)  # somebody else neither
        assert len(provider.refreshes) == asked
        assert live(browser) and live(other)
        clock[0] += 0.01
        assert claims_of(provider, token_of(ask(other)))["sub"] == BOB["sub"]
        assert claims_of(provider, token_of(ask(browser)))["sub"] == ADA["sub"]
        assert 0 < data_pages.RETRY_AFTER_FAILURE_S <= 10


def test_a_cached_token_is_served_while_the_provider_cannot_be_asked(
        app, browser, provider, admin):
    signed_in(browser, provider, admin)
    mine = token_of(ask(browser))
    with console(app) as other:
        signed_in(other, provider, admin, BOB)
        provider.down = True
        refused(ask(other), 503, data_pages.CODE_UNAVAILABLE)
        assert token_of(ask(browser)) == mine


class Hanging:
    """The provider's token endpoint, accepting calls and not answering until released."""

    def __init__(self, provider, monkeypatch, *, then_fail: bool) -> None:
        self.entered = threading.Semaphore(0)
        self.release = threading.Event()
        answer = provider.token_post

        def token_post(settings, url, form):
            self.entered.release()
            assert self.release.wait(20)
            if then_fail:
                provider.refreshes.append(dict(form))
                raise TimeoutError("timed out")
            return answer(settings, url, form)

        monkeypatch.setattr(oidc, "_token_post", token_post)


def in_threads(count: int, call) -> tuple[list, list[threading.Thread]]:
    """`call()` on `count` threads; the outcomes (a value or the exception) as they come."""
    outcomes: list = []

    def run() -> None:
        try:
            outcomes.append(call())
        except Exception as exc:  # noqa: BLE001 — the outcome under test
            outcomes.append(exc)

    threads = [threading.Thread(target=run, daemon=True) for _ in range(count)]
    for thread in threads:
        thread.start()
    return outcomes, threads


def until(condition, seconds: float = 10.0) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "the condition never held"
        time.sleep(0.005)


def test_requests_queued_behind_a_failed_trade_share_that_failure(
        browser, provider, admin, monkeypatch):
    ada = signed_in(browser, provider, admin)
    hanging = Hanging(provider, monkeypatch, then_fail=True)
    outcomes, threads = in_threads(
        6, lambda: data_pages.token_for(ada.id, ada.session_epoch, get_settings()))
    assert hanging.entered.acquire(timeout=10)
    until(lambda: data_pages.waiting() == 6)
    hanging.release.set()
    for thread in threads:
        thread.join(10)
    assert [(type(o), getattr(o, "code", None), getattr(o, "status_code", None))
            for o in outcomes] == [(AppError, data_pages.CODE_UNAVAILABLE, 503)] * 6
    assert len(provider.refreshes) == 1  # asked once; five shared the answer
    assert data_pages.waiting() == 0


def test_only_so_many_requests_wait_for_a_hanging_provider_and_the_rest_of_the_console_answers(
        app, browser, provider, admin, monkeypatch):
    ada = signed_in(browser, provider, admin)
    with console(app) as other:
        bob = signed_in(other, provider, admin, BOB)
        assert 0 < data_pages.MAX_WAITING <= 20  # the back end has 40 worker threads
        monkeypatch.setattr(data_pages, "MAX_WAITING", 3)
        hanging = Hanging(provider, monkeypatch, then_fail=False)
        settings = get_settings()
        first, ada_threads = in_threads(
            2, lambda: data_pages.token_for(ada.id, ada.session_epoch, settings))
        second, bob_threads = in_threads(
            1, lambda: data_pages.token_for(bob.id, bob.session_epoch, settings))
        until(lambda: data_pages.waiting() == 3)
        # one more — of either person — is answered at once, while the others still wait
        began = time.monotonic()
        refused(ask(browser), 503, data_pages.CODE_UNAVAILABLE)
        refused(ask(other), 503, data_pages.CODE_UNAVAILABLE)
        assert admin.get("/api/users").status_code == 200
        assert time.monotonic() - began < 5 and data_pages.waiting() == 3
        assert first == [] and second == []
        hanging.release.set()
        for thread in [*ada_threads, *bob_threads]:
            thread.join(10)
        assert len(set(first)) == 1 and len(second) == 1 and first[0] != second[0]
        assert claims_of(provider, first[0])["sub"] == ADA["sub"]
        assert claims_of(provider, second[0])["sub"] == BOB["sub"]
        # the places are given back: nobody is refused once the provider has answered
        assert data_pages.waiting() == 0
        data_pages.reset_cache()
        token_of(ask(browser))


def test_the_refresh_grant_waits_three_seconds_at_most_for_the_provider(monkeypatch):
    """A provider that accepts the connection and says nothing: the call gives up after
    its own short timeout — not the ten seconds a sign-in allows."""
    assert 0 < oidc._REFRESH_TIMEOUT_S <= 3 < oidc._HTTP_TIMEOUT_S
    monkeypatch.setattr(oidc, "_REFRESH_TIMEOUT_S", 0.3)
    silent = socket.socket()
    silent.bind(("127.0.0.1", 0))
    silent.listen(1)
    try:
        began = time.monotonic()
        with pytest.raises((TimeoutError, OSError)):
            REAL_TOKEN_POST(Settings(), f"http://127.0.0.1:{silent.getsockname()[1]}/token",
                             {"grant_type": "refresh_token"})
        assert 0.25 <= time.monotonic() - began < 3
    finally:
        silent.close()


@pytest.mark.parametrize("audiences", [
    {SCOPE: "coa-web"},  # the scope exists and adds another audience
    {SCOPE: AUDIENCE, "profile": "account"},  # a third verifier would accept it
])
def test_a_token_for_an_unexpected_audience_is_never_forwarded(
        browser, provider, admin, audiences):
    provider.scope_audiences = audiences
    signed_in(browser, provider, admin)
    refused(ask(browser), 503, "coa.delegation_misconfigured")
    assert live(browser)


def test_a_token_issued_for_somebody_else_is_never_forwarded(
        browser, provider, admin, monkeypatch):
    signed_in(browser, provider, admin)
    issue = oidc_fakes.FakeProvider.access_token
    monkeypatch.setattr(provider, "access_token",
                        lambda **identity: issue(provider, **{**identity, "sub": BOB["sub"]}))
    response = ask(browser)
    assert response.status_code == 401
    assert data_pages.AUTHORIZATION_HEADER not in response.headers


# ─── where the token is not ────────────────────────────────────────────────────


def test_the_token_is_in_no_log_no_ledger_row_and_no_answer_body(
        browser, provider, admin, caplog):
    caplog.set_level(logging.DEBUG)
    user = signed_in(browser, provider, admin)
    response = ask(browser)
    token = token_of(response)
    status = browser.get("/api/auth/status")
    assert token not in caplog.text and token not in status.text
    assert token not in json.dumps(dict(status.headers))
    assert token not in repr(list(data_pages._CACHE.values()))
    db = SessionLocal()
    try:
        rows = db.query(OidcSession).filter(OidcSession.user_id == user.id).all()
        assert all(token not in json.dumps([row.refresh_token, row.id_token]) for row in rows)
    finally:
        db.close()
    assert f"user_id={user.id}" in caplog.text  # that it was traded is logged; for whom


# ─── one contract, three places: the back end, nginx and the pages ─────────────


def _text(relative: str) -> str:
    from pathlib import Path

    return (Path(__file__).resolve().parents[3] / relative).read_text()


def test_nginx_asks_with_the_marker_and_reads_the_headers_this_route_writes():
    site = _text("infra/ec2/nginx-site.sh")
    assert (f"proxy_set_header {data_pages.SUBREQUEST_HEADER} {data_pages.SUBREQUEST_VALUE};"
            in site)
    assert f'proxy_set_header {data_pages.SUBREQUEST_HEADER} "";' in site   # from a client
    assert f"proxy_set_header {data_pages.ORIGINAL_METHOD_HEADER} \\$request_method;" in site
    lowered = data_pages.AUTHORIZATION_HEADER.lower().replace("-", "_")
    assert f"auth_request_set \\$coa_authorization \\$upstream_http_{lowered};" in site
    assert f"proxy_hide_header {data_pages.AUTHORIZATION_HEADER};" in site
    refusal = data_pages.REFUSAL_HEADER.lower().replace("-", "_")
    assert f"auth_request_set \\$coa_refusal \\$upstream_http_{refusal};" in site
    user = data_pages.USER_HEADER.lower().replace("-", "_")
    assert f"auth_request_set \\$coa_user \\$upstream_http_{user};" in site
    assert f"proxy_hide_header {data_pages.USER_HEADER};" in site
    assert "limit_conn_zone \\$coa_user " in site   # … and counts by it, not by the cookie
    # nginx answers 401 at once without the session cookie: the cookie it looks for is ours
    from app.routers.auth import COOKIE_NAME
    assert f"NGINX_SESSION_COOKIE_VAR='$cookie_{COOKIE_NAME}'" in site
    # every reason this module refuses with has its own sentence at nginx
    for code in (data_pages.CODE_NO_IDENTITY, data_pages.CODE_CROSS_SITE,
                 data_pages.CODE_UNAVAILABLE, data_pages.CODE_NOT_SUPPORTED,
                 coa_delegation.CODE_SIGN_IN_AGAIN, coa_delegation.CODE_MISCONFIGURED,
                 "auth.required"):
        assert f'"{code}"' in site, code


def test_every_session_cookie_the_console_issues_has_the_shape_nginx_lets_through(
        browser, provider, admin):
    """nginx answers 401 itself for a cookie that does not look like one of ours (so that a
    cookie in quotes is not a second session to it): ours must always look like ours."""
    (shape,) = re.findall(r"^NGINX_SESSION_COOKIE_SHAPE='(.*)'$",
                          _text("infra/ec2/nginx-site.sh"), re.M)
    signed_in(browser, provider, admin)
    for client in (browser, admin):   # a person's, and the built-in administrator's
        value = client.cookies["launchpad_session"]
        assert re.fullmatch(shape, value), value[:12]
        # what nginx refuses, the back end would have read as the same session
        assert not re.fullmatch(shape, f'"{value}"')
        assert not re.fullmatch(shape, value.replace(".", "\\."))


def test_the_pages_send_the_header_and_use_the_paths_the_host_forwards():
    seam = _text("frontend/src/coa/auth/session.ts")
    assert f'export const DATA_REQUEST_HEADER = "{data_pages.ANTI_FORGERY_HEADER}";' in seam
    # its two values: every request's, and the one repeat of a request the entry refused
    assert f'export const DATA_REQUEST_RETRY = "{data_pages.RETRY_VALUE}";' in seam
    assert ('headers.set(DATA_REQUEST_HEADER, repeat ? DATA_REQUEST_RETRY : '
            f'"{data_pages.ANTI_FORGERY_VALUE}");') in seam
    assert seam.count("headers.set(DATA_REQUEST_HEADER") == 1
    assert 'export const DOWNLOAD_PREFIX = "/api/coa/files/";' in seam
    site = _text("infra/ec2/nginx-site.sh")
    assert "location ^~ /api/coa/files/ {" in site
    # the refusals the pages treat as "the session is over" are the 401 codes nginx writes
    for code in ("auth.required", coa_delegation.CODE_SIGN_IN_AGAIN):
        assert f'"{code}"' in seam and f'"{code}"' in site
    pages = _text("infra/ec2/data-pages.sh")
    assert '"apiEndpoint": "/api/coa/data",' in pages and "location ^~ /api/coa/data/ {" in site
    assert '"agentCoreEndpoint": "/api/coa/agentcore/serve/",' in pages
    assert "location ^~ /api/coa/agentcore/serve/ {" in site
    # the event the pages raise is the one the console's own client raises
    api = _text("frontend/src/lib/api.ts")
    assert 'export const AUTH_UNAUTHORIZED_EVENT = "launchpad-unauthorized";' in api
    assert 'export const SESSION_LOST_EVENT = "launchpad-unauthorized";' in seam
