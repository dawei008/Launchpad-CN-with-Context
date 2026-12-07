"""The data pages' token under retries and waits, one test per rule. Each of these is a
way the token could go wrong:

1. one account's marked requests (`X-Launchpad-Data: retry`) take every place in the queue
   for the provider, which is everybody's;
2. a request that waited — for a worker thread, for the account's lock — while its session
   ended is handed a token of the sign-in the person made afterwards;
3. the bound on trading again is measured from before the provider was asked, so a slow
   trade makes every retry queued behind it trade again;
4. within the bound, a retry is handed the very token COA's entry has just refused.
"""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from starlette.testclient import TestClient

from app.core.config import get_settings
from app.services import coa_delegation, data_pages, identity_provider, oidc
from tests.coa_delegation.conftest import ADA, BOB, console, oidc_rows, signed_in, sso
from tests.coa_delegation.test_data_pages import (
    NGINX,
    PATH,
    ask,
    in_threads,
    patch_user,
    refused,
    token_of,
    until,
)
from tests.oidc_fakes import CONSOLE

SCOPE = "coa-console"
AUDIENCE = identity_provider.KeycloakProvider.CONSOLE_AUDIENCE
RETRY = {data_pages.ANTI_FORGERY_HEADER: data_pages.RETRY_VALUE}
ADA_AGAIN = {**ADA, "sid": "sid-a-again"}


@pytest.fixture(autouse=True)
def data_pages_on(provider):
    assert get_settings().coa_console_scope == SCOPE
    provider.scope_audiences = {SCOPE: AUDIENCE}
    provider.sign_in_scopes_matter = True
    data_pages.reset_cache()
    yield
    data_pages.reset_cache()


def with_cookie(app, cookie: str, **headers):
    """nginx's question for a request that carries exactly this session cookie."""
    client = TestClient(app, base_url=CONSOLE, follow_redirects=False)
    return client.get(PATH, headers={**NGINX, "Cookie": f"launchpad_session={cookie}", **headers})


def sid_of(answer) -> str | None:
    handed = answer.headers.get(data_pages.AUTHORIZATION_HEADER, "").partition(" ")[2]
    return jwt.decode(handed, options={"verify_signature": False})["sid"] if handed else None


# ─── 1. the queue for the provider is everybody's ──────────────────────────────


class SlowFor:
    """The provider's token endpoint, slow for the refresh tokens in `whose` only."""

    def __init__(self, provider, monkeypatch, whose: set[str]) -> None:
        self.entered = threading.Semaphore(0)
        self.release = threading.Event()
        answer = provider.token_post

        def token_post(settings, url, form):
            if form.get("grant_type") == "refresh_token" and form.get("refresh_token") in whose:
                self.entered.release()
                assert self.release.wait(20)
            return answer(settings, url, form)

        monkeypatch.setattr(oidc, "_token_post", token_post)


def test_one_accounts_marked_requests_do_not_take_every_place_in_the_queue(
        app, browser, provider, admin, monkeypatch):
    """An ordinary request of an account with a good cached token never waits for the
    provider. A marked one passes the cache over and may wait behind the account's one
    trade — for as long as a slow provider takes — and nginx lets one cookie send sixty at
    once before the back end is asked."""
    ada = signed_in(browser, provider, admin)
    token_of(ask(browser))                                   # Ada has a good cached token
    adas = set(provider.refresh_tokens())
    cookie = browser.cookies.get("launchpad_session")
    with console(app) as other:
        signed_in(other, provider, admin, BOB)               # Bob: signed in, no token yet
        data_pages._CACHE[(ada.id, ada.session_epoch)].traded_at -= 10
        slow = SlowFor(provider, monkeypatch, adas)
        outcomes, threads = in_threads(16, lambda: with_cookie(app, cookie, **RETRY))
        try:
            assert slow.entered.acquire(timeout=10)          # one of Ada's went to the provider
            # … of the others, a page's worth queue behind it and the rest are told at once
            until(lambda: len(outcomes) == 16 - data_pages.MAX_RETRIES_WAITING)
            assert data_pages.waiting() == data_pages.MAX_RETRIES_WAITING < data_pages.MAX_WAITING
            for told in outcomes:
                refused(told, 503, data_pages.CODE_UNAVAILABLE)
            bob = ask(other)                                 # an ordinary request of somebody else
            assert bob.status_code == 204, (
                f"{bob.status_code} {bob.json().get('code')}: {data_pages.waiting()} of "
                f"{data_pages.MAX_WAITING} places are held by one account's marked requests")
        finally:
            slow.release.set()
            for thread in threads:
                thread.join(20)
    # the six that waited share the one trade; nothing is left counted
    served = {token_of(answer) for answer in outcomes if answer.status_code == 204}
    assert len(served) == 1 and len(outcomes) == 16
    assert data_pages.waiting() == 0 and data_pages._RETRIES_WAITING == {}


def test_an_accounts_unmarked_requests_are_not_counted_as_retries(
        app, browser, provider, admin, monkeypatch):
    """The bound is on the marker alone: the requests of a page that opens with nothing
    cached all queue."""
    signed_in(browser, provider, admin)
    cookie = browser.cookies.get("launchpad_session")
    slow = SlowFor(provider, monkeypatch, set(provider.refresh_tokens()))
    outcomes, threads = in_threads(10, lambda: with_cookie(app, cookie))
    try:
        assert slow.entered.acquire(timeout=10)
        until(lambda: data_pages.waiting() == 10)
        assert outcomes == [] and data_pages._RETRIES_WAITING == {}
    finally:
        slow.release.set()
        for thread in threads:
            thread.join(20)
    assert len({token_of(answer) for answer in outcomes}) == 1 and len(outcomes) == 10


# ─── 2. a request that waited while its session ended ──────────────────────────


def sign_out_and_in_again(app, first, second, provider, user_id: str, old_cookie: str) -> str:
    """Every session of the account ends; the person signs in again. Returns the provider
    session of the new sign-in — the only one the console keeps for the account now."""
    assert first.post("/api/auth/logout").status_code == 200
    assert with_cookie(app, old_cookie).status_code == 401      # a NEW request: refused
    assert sso(second, provider, **ADA_AGAIN).headers["location"] == "/"
    (again,) = oidc_rows(user_id)
    return again.idp_session_id


class SlowAnswer:
    """The provider decides a refresh grant when it arrives; its answer takes long."""

    def __init__(self, provider, monkeypatch) -> None:
        self.entered = threading.Semaphore(0)
        self.release = threading.Event()
        answer = provider.token_post

        def token_post(settings, url, form):
            decided = answer(settings, url, form)
            if form.get("grant_type") == "refresh_token":
                self.entered.release()
                assert self.release.wait(20)
            return decided

        monkeypatch.setattr(oidc, "_token_post", token_post)


def test_a_request_that_waited_for_the_accounts_lock_gets_no_token_of_a_later_sign_in(
        app, provider, admin, monkeypatch):
    """Nothing is stood in for but the provider's slowness. Neither the request that was
    asking the provider when the sessions ended nor the one queued behind it is answered
    with a token; the queued one asks the provider nothing."""
    with console(app) as first, console(app) as second:
        ada = signed_in(first, provider, admin)
        old_cookie = first.cookies.get("launchpad_session")
        slow = SlowAnswer(provider, monkeypatch)
        # one request of the cookie trades (holding the account's lock meanwhile) …
        holder, holder_threads = in_threads(1, lambda: with_cookie(app, old_cookie))
        assert slow.entered.acquire(timeout=10)
        # … and one more, past the session check, waits its turn
        queued, queued_threads = in_threads(1, lambda: with_cookie(app, old_cookie))
        until(lambda: data_pages.waiting() == 2)
        new_sid = sign_out_and_in_again(app, first, second, provider, ada.id, old_cookie)
        traded = len(provider.refreshes)
        slow.release.set()
        for thread in [*holder_threads, *queued_threads]:
            thread.join(20)
        (answer,) = queued
        assert sid_of(answer) != new_sid, (
            f"the ended session's request was answered {answer.status_code} with a token of "
            f"the sign-in made after the sign-out ({new_sid!r})")
        for ended in (answer, *holder):
            refused(ended, 401, "auth.required")
        assert len(provider.refreshes) == traded
        # the person's new session is untouched, and gets its own token
        assert sid_of(ask(second)) == new_sid


class WaitingForAThread:
    """A request that has passed the middleware and waits for a worker thread: held at
    the first statement of the route's service function, before it has read anything."""

    def __init__(self, monkeypatch) -> None:
        self.hold = True
        self.arrived = threading.Semaphore(0)
        self.go = threading.Event()
        real = data_pages.enabled

        def enabled(settings=None):
            if self.hold:
                self.arrived.release()
                assert self.go.wait(20)
            return real(settings)

        monkeypatch.setattr(data_pages, "enabled", enabled)


@pytest.mark.parametrize("cached", [True, False], ids=["had_a_cached_token", "had_none"])
@pytest.mark.parametrize("marked", [False, True], ids=["ordinary", "retry"])
def test_a_request_that_waited_for_a_worker_thread_gets_no_token_of_a_later_sign_in(
        app, provider, admin, monkeypatch, cached, marked):
    with console(app) as first, console(app) as second:
        ada = signed_in(first, provider, admin)
        old_cookie = first.cookies.get("launchpad_session")
        if cached:
            token_of(with_cookie(app, old_cookie))
        waiting = WaitingForAThread(monkeypatch)
        headers = RETRY if marked else {}
        queued, threads = in_threads(1, lambda: with_cookie(app, old_cookie, **headers))
        assert waiting.arrived.acquire(timeout=10)
        waiting.hold = False
        new_sid = sign_out_and_in_again(app, first, second, provider, ada.id, old_cookie)
        traded = len(provider.refreshes)
        waiting.go.set()
        for thread in threads:
            thread.join(20)
        (answer,) = queued
        assert sid_of(answer) != new_sid, (
            f"the ended session's request was answered {answer.status_code} with a token of "
            f"the sign-in made after the sign-out ({new_sid!r})")
        refused(answer, 401, "auth.required")
        assert len(provider.refreshes) == traded


@pytest.mark.parametrize("how", ["disabled", "ran_out"])
def test_a_request_that_waited_while_the_account_was_closed_gets_no_cached_token(
        app, browser, provider, admin, monkeypatch, how):
    """The same wait, and no new sign-in: the cached token's sign-in may still be kept (an
    account that ran out is swept minutes later) — the session is what is read again."""
    user = signed_in(browser, provider, admin)
    cookie = browser.cookies.get("launchpad_session")
    token_of(with_cookie(app, cookie))
    waiting = WaitingForAThread(monkeypatch)
    queued, threads = in_threads(1, lambda: with_cookie(app, cookie))
    assert waiting.arrived.acquire(timeout=10)
    waiting.hold = False
    if how == "disabled":
        assert admin.patch(f"/api/users/{user.id}", json={"status": "disabled"}).status_code == 200
    else:
        past = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
        patch_user(user.id, expires_at=past)
    traded = len(provider.refreshes)
    waiting.go.set()
    for thread in threads:
        thread.join(20)
    (answer,) = queued
    refused(answer, 401, "auth.required")
    assert len(provider.refreshes) == traded


# ─── 3. the bound counts from the provider's answer ────────────────────────────


def test_a_slow_trade_does_not_make_every_queued_retry_trade_again(
        browser, provider, admin, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(data_pages.time, "monotonic", lambda: now[0])
    signed_in(browser, provider, admin)
    token_of(ask(browser))
    now[0] += 60
    real = coa_delegation.user_token

    def slow(*args, **kwargs):
        granted = real(*args, **kwargs)
        now[0] += data_pages.RETRADE_AFTER_REFUSAL_S     # the provider took this long
        return granted

    monkeypatch.setattr(coa_delegation, "user_token", slow)
    before = len(provider.refreshes)
    for _ in range(6):                                    # one page's retries, one by one
        token_of(ask(browser, **RETRY))
    trades = len(provider.refreshes) - before
    assert trades == 1, f"{trades} trades for one page's six retries"


# ─── 4. the retry never carries the token that was refused ─────────────────────


def test_the_retry_is_not_handed_the_token_the_entry_just_refused(
        browser, provider, admin, monkeypatch):
    """However young: a token an ordinary request traded is the one every request since
    carried. The provider ended the session here, so the trade is refused and the person
    is told to sign in again by the back end — which then has examined it."""
    now = [1000.0]
    monkeypatch.setattr(data_pages.time, "monotonic", lambda: now[0])
    signed_in(browser, provider, admin)
    first = token_of(ask(browser))
    now[0] += data_pages.RETRADE_AFTER_REFUSAL_S - 1
    provider.ended.add(ADA["sid"])                 # ended at the provider; the console not told
    assert not provider.session_alive(first)       # what the entry answers 401 to
    response = ask(browser, **RETRY)
    handed = response.headers.get(data_pages.AUTHORIZATION_HEADER, "").partition(" ")[2]
    assert handed != first, "the retry carries the very token the entry refused"
    refused(response, 401, coa_delegation.CODE_SIGN_IN_AGAIN)


def test_a_young_token_is_traded_again_for_a_retry_when_the_account_has_another_sign_in(
        app, provider, admin, monkeypatch):
    """Two sessions at the provider; the newer one — the one the token came from — is ended
    there. The retry gets a token of the other, within the bound too."""
    now = [1000.0]
    with console(app) as first, console(app) as second:
        signed_in(first, provider, admin)
        real_time = time.time
        with monkeypatch.context() as later:   # (a cookie names the second it ends at)
            later.setattr(time, "time", lambda: real_time() + 5)
            assert sso(second, provider, **ADA_AGAIN).headers["location"] == "/"
        monkeypatch.setattr(data_pages.time, "monotonic", lambda: now[0])
        assert sid_of(ask(first)) == ADA_AGAIN["sid"]
        now[0] += 1
        provider.ended.add(ADA_AGAIN["sid"])
        retried = ask(first, **RETRY)
        assert sid_of(retried) == ADA["sid"] and provider.session_alive(token_of(retried))
        # … and that one, traded for a retry a moment ago, is what the page's other retries get
        traded = len(provider.refreshes)
        assert token_of(ask(first, **RETRY)) == token_of(retried)
        assert len(provider.refreshes) == traded
