"""The data pages' cached token lives no longer than the sign-in it was traded from.

The case: an account runs out while its owner is using the console, an administrator
extends it a minute later, and the person signs in again. The sign-in before was forgotten
and revoked when the account ran out, which ends its session at the provider, and COA's
entry confirms every token there — a token traded from that sign-in and still handed out
would have every data request answered 401 until it ran out.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta

import jwt
import pytest

from app.core.config import get_settings
from app.core.db import SessionLocal
from app.core.errors import AppError
from app.models.ledger import OidcSession, User
from app.services import coa_delegation, data_pages, identity_provider, token_revocation
from app.services import users as users_service
from tests.coa_delegation.conftest import ADA, BOB, console, oidc_rows, signed_in, sso
from tests.coa_delegation.test_data_pages import ask, live, patch_user, refused, token_of

SCOPE = "coa-console"
AUDIENCE = identity_provider.KeycloakProvider.CONSOLE_AUDIENCE
# the same person, signing in at the provider once more: a new session there
ADA_AGAIN = {**ADA, "sid": "sid-a-again"}


@pytest.fixture(autouse=True)
def data_pages_on(provider):
    assert get_settings().coa_console_scope == SCOPE
    provider.scope_audiences = {SCOPE: AUDIENCE}
    provider.sign_in_scopes_matter = True
    provider.revocation_ends_session = True
    data_pages.reset_cache()
    token_revocation.reset()
    yield
    token_revocation.drain()
    data_pages.reset_cache()


def sweep() -> None:
    """The periodic pass of the hub (`token_revocation.Sweep`), and the revocations it and
    the transactions before it left to send."""
    token_revocation.once()
    token_revocation.drain()
    token_revocation.send_pending()


def entry_accepts(provider, token: str) -> bool:
    """COA's entry confirms the token at the provider before it forwards anything."""
    return provider.session_alive(token)


def run_out(user_id: str) -> None:
    patch_user(user_id, expires_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1))


def test_after_the_account_ran_out_and_was_extended_the_new_sign_in_reads_data(
        browser, provider, admin):
    """The case, step by step."""
    user = signed_in(browser, provider, admin)
    before = token_of(ask(browser))
    assert entry_accepts(provider, before)

    run_out(user.id)                                # the account's last day ends
    assert ask(browser).status_code == 401          # … and the data pages with it
    sweep()                                         # the lapsed account's sign-in is forgotten
    assert oidc_rows(user.id) == []                 # … and revoked at the provider
    assert not entry_accepts(provider, before)

    extended = admin.patch(f"/api/users/{user.id}", json={"extend_days": 14})
    assert extended.status_code == 200, extended.text
    assert sso(browser, provider, **ADA_AGAIN).headers["location"] == "/"

    token = token_of(ask(browser))
    assert token != before
    assert entry_accepts(provider, token)


# ─── the cached token goes with its sign-in, whichever way that sign-in goes ───


def test_a_sign_in_that_ran_out_does_not_leave_its_token_to_the_accounts_other_session(
        app, provider, admin, monkeypatch):
    """Two browsers, two sessions at the provider. The token is traded from the newer
    sign-in and shared by both; when that sign-in's eight hours are over — no new session
    epoch, the other cookie is as good as before — the token goes with it."""
    with console(app) as first, console(app) as second:
        user = signed_in(first, provider, admin)
        now = time.time
        with monkeypatch.context() as later:   # (a cookie names the second it ends at)
            later.setattr(time, "time", lambda: now() + 5)
            assert sso(second, provider, **ADA_AGAIN).headers["location"] == "/"
        newer = max(oidc_rows(user.id), key=lambda row: row.created_at)
        assert newer.idp_session_id == ADA_AGAIN["sid"]
        shared = token_of(ask(first))
        assert jwt.decode(shared, options={"verify_signature": False})["sid"] == ADA_AGAIN["sid"]

        db = SessionLocal()
        try:
            db.get(OidcSession, newer.handle_hash).expires_at = datetime.now(UTC) - timedelta(
                seconds=1)
            db.commit()
        finally:
            db.close()
        sweep()
        assert not entry_accepts(provider, shared)

        token = token_of(ask(first))
        assert token != shared and entry_accepts(provider, token)


def test_a_sign_in_the_provider_no_longer_renews_does_not_leave_its_token_behind(
        browser, provider, admin):
    """A turn found the sign-in's refresh token run out at the provider (its session there
    is over; the console's is not ended for that): the row stays, without a token to trade.
    The data pages say "sign in again" at once, not when the cached token runs out."""
    user = signed_in(browser, provider, admin)
    token_of(ask(browser))
    provider.lapsed.update(provider.refresh_tokens())
    with pytest.raises(AppError) as turned_away:
        coa_delegation.user_token(user.id)
    assert turned_away.value.code == coa_delegation.CODE_SIGN_IN_AGAIN
    assert [row.refresh_token for row in oidc_rows(user.id)] == [None]

    response = ask(browser)
    assert response.status_code == 401
    assert response.json()["code"] == coa_delegation.CODE_SIGN_IN_AGAIN
    assert data_pages.AUTHORIZATION_HEADER not in response.headers


def test_a_sign_in_row_that_is_simply_gone_takes_the_token_with_it(browser, provider, admin):
    """However the row went — here by a write no function of the console makes."""
    user = signed_in(browser, provider, admin)
    token_of(ask(browser))
    db = SessionLocal()
    try:
        db.query(OidcSession).filter(OidcSession.user_id == user.id).delete()
        db.commit()
    finally:
        db.close()
    response = ask(browser)
    assert response.status_code == 401
    assert data_pages.AUTHORIZATION_HEADER not in response.headers


def test_a_token_whose_sign_in_is_not_known_is_never_kept(browser, provider, admin, monkeypatch):
    """A trade that does not say which sign-in it used cannot be followed: not cached."""
    signed_in(browser, provider, admin)
    real = coa_delegation.user_token

    def anonymous(*args, **kwargs):
        granted = real(*args, **kwargs)
        return coa_delegation.UserToken(granted.token, granted.subject, granted.expires_in)

    monkeypatch.setattr(coa_delegation, "user_token", anonymous)
    assert token_of(ask(browser)) != token_of(ask(browser))
    assert len(provider.refreshes) == 2


def test_another_accounts_sign_in_does_not_keep_a_token_alive(app, provider, admin):
    with console(app) as hers, console(app) as his:
        ada = signed_in(hers, provider, admin, ADA)
        bob = signed_in(his, provider, admin, BOB)
        (bobs,) = oidc_rows(bob.id)
        (adas,) = oidc_rows(ada.id)
        assert coa_delegation.sign_in_kept(ada.id, adas.handle_hash)
        assert not coa_delegation.sign_in_kept(ada.id, bobs.handle_hash)
        assert not coa_delegation.sign_in_kept(ada.id, "")


# ─── the retry of a request COA's entry answered 401 ───────────────────────────


RETRY = {data_pages.ANTI_FORGERY_HEADER: data_pages.RETRY_VALUE}


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(data_pages.time, "monotonic", lambda: now[0])
    return now


def test_a_token_the_entry_refused_is_traded_once_more(browser, provider, admin, clock):
    """The provider ended the session's tokens and the console was not told (no row
    changed): the cached token is refused by the entry; the page's retry gets a new one."""
    signed_in(browser, provider, admin)
    refused = token_of(ask(browser))
    clock[0] += data_pages.RETRADE_AFTER_REFUSAL_S
    assert token_of(ask(browser)) == refused        # an ordinary request: the cached one
    retried = token_of(ask(browser, **RETRY))
    assert retried != refused and len(provider.refreshes) == 2
    # and that is the token from now on
    assert token_of(ask(browser)) == retried and len(provider.refreshes) == 2


def test_the_retries_of_one_page_trade_once(browser, provider, admin, clock):
    """A page's requests come several at a time, and so do their retries."""
    signed_in(browser, provider, admin)
    token_of(ask(browser))
    clock[0] += 60
    retried = {token_of(ask(browser, **RETRY)) for _ in range(6)}
    assert len(retried) == 1 and len(provider.refreshes) == 2


def test_nobody_makes_the_console_ask_the_provider_in_a_loop(browser, provider, admin, clock):
    """A person the entry refuses whatever the token (or a script sending the marker): one
    trade per `RETRADE_AFTER_REFUSAL_S` at most, and the token is the account's own."""
    user = signed_in(browser, provider, admin)
    token_of(ask(browser))
    for _ in range(50):
        clock[0] += data_pages.RETRADE_AFTER_REFUSAL_S / 10
        claims = jwt.decode(token_of(ask(browser, **RETRY)), options={"verify_signature": False})
        assert claims["sub"] == user.idp_subject
    assert len(provider.refreshes) <= 1 + 5


def test_a_retry_carries_the_same_kind_of_token_as_the_request_before(
        browser, provider, admin, clock):
    signed_in(browser, provider, admin)
    first = jwt.decode(token_of(ask(browser)), options={"verify_signature": False})
    clock[0] += 60
    again = jwt.decode(token_of(ask(browser, **RETRY)), options={"verify_signature": False})
    same = ("iss", "aud", "azp", "sub", "sid", "scope", "email", "groups")
    assert {name: first.get(name) for name in same} == {name: again.get(name) for name in same}
    assert again["exp"] - again["iat"] == first["exp"] - first["iat"]
    assert provider.refreshes[-1]["scope"] == provider.refreshes[0]["scope"]


@pytest.mark.parametrize("ended", ["disabled", "expired", "signed_out", "deleted", "demoted"])
def test_a_retry_opens_nothing_for_somebody_who_may_not_use_the_console(
        browser, provider, admin, clock, ended):
    """The marker is read after every check an ordinary request passes, never instead."""
    user = signed_in(browser, provider, admin)
    token_of(ask(browser))
    cookie = browser.cookies.get("launchpad_session")
    if ended == "disabled":
        assert admin.patch(f"/api/users/{user.id}", json={"status": "disabled"}).status_code == 200
    elif ended == "expired":
        run_out(user.id)
    elif ended == "signed_out":
        assert browser.post("/api/auth/logout").status_code == 200
    elif ended == "deleted":
        assert admin.delete(f"/api/users/{user.id}").status_code == 200
    else:
        db = SessionLocal()
        try:
            users_service.end_sessions(db, db.get(User, user.id))
            db.commit()
        finally:
            db.close()
    clock[0] += 60
    traded = len(provider.refreshes)
    response = ask(browser, Cookie=f"launchpad_session={cookie}", **RETRY)
    assert response.status_code == 401
    assert data_pages.AUTHORIZATION_HEADER not in response.headers
    assert len(provider.refreshes) == traded


def test_a_retry_is_refused_like_any_request_from_elsewhere(browser, provider, admin, clock):
    signed_in(browser, provider, admin)
    token_of(ask(browser))
    clock[0] += 60
    traded = len(provider.refreshes)
    for headers in ({"Origin": "https://elsewhere.example"}, {"Sec-Fetch-Site": "cross-site"},
                    {"Sec-Fetch-Site": "same-site"}):
        refused(ask(browser, **RETRY, **headers), 403, data_pages.CODE_CROSS_SITE)
    refused(ask(admin, **RETRY), 403, data_pages.CODE_NO_IDENTITY)
    assert len(provider.refreshes) == traded


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH"])
def test_the_retry_of_a_write_is_the_consoles_own_request_too(
        browser, provider, admin, clock, method):
    """The marker is a value of the header a form cannot add; no other value is."""
    signed_in(browser, provider, admin)
    token_of(ask(browser, method, **RETRY))
    for value in ("0", "", "retry ", "RETRY", "1, retry", "true"):
        refused(ask(browser, method, **{data_pages.ANTI_FORGERY_HEADER: value}),
                403, data_pages.CODE_CROSS_SITE)


def test_a_retry_while_the_provider_cannot_be_asked_is_503_and_keeps_the_token(
        browser, provider, admin, clock):
    """A retry that cannot trade does not throw away what the other requests still use."""
    signed_in(browser, provider, admin)
    kept = token_of(ask(browser))
    clock[0] += 60
    provider.down = True
    refused(ask(browser, **RETRY), 503, data_pages.CODE_UNAVAILABLE)
    assert token_of(ask(browser)) == kept
    assert live(browser)
