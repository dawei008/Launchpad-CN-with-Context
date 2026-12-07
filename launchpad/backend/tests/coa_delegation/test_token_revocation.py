"""A refresh token the console stops keeping is revoked at the identity provider
(`services/token_revocation.py`)."""

from __future__ import annotations

import dataclasses
import logging
import threading
from datetime import UTC, datetime, timedelta

import pytest
from starlette.testclient import TestClient

from app.core.config import get_settings
from app.core.db import SessionLocal
from app.main import create_app
from app.models.ledger import OidcSession, PendingRevocation, User
from app.services import coa_delegation, identity_provider, oidc, token_revocation
from app.services import users as users_service
from tests import oidc_fakes
from tests.coa_delegation.conftest import ADA, BOB, console, oidc_rows, signed_in, sso
from tests.oidc_fakes import CLIENT_ID, CLIENT_SECRET, ISSUER


def kept(user: User) -> list[str | None]:
    """The refresh tokens the console keeps for the account, in the clear."""
    settings = get_settings()
    return [coa_delegation.unseal(row.refresh_token, settings) for row in oidc_rows(user.id)]


def revoked(provider) -> list[str]:
    token_revocation.drain()
    return [form["token"] for form in provider.revocations]


def still_good(token: str) -> bool:
    """Would the provider still trade `token`?"""
    try:
        oidc.refresh_access_token(get_settings(), token)
    except oidc.RefreshRefused:
        return False
    return True


def live(client) -> bool:
    return client.get("/api/auth/status").json()["authenticated"] is True


def in_ledger(change) -> None:
    db = SessionLocal()
    try:
        change(db)
        db.commit()
    finally:
        db.close()


# ─── sign-out ──────────────────────────────────────────────────────────────────


def test_signing_out_revokes_the_kept_refresh_token_at_the_provider(browser, provider, admin):
    ada = signed_in(browser, provider, admin)
    (token,) = kept(ada)
    assert browser.post("/api/auth/logout").status_code == 200
    assert revoked(provider) == [token]
    # the standard request of the console's own confidential client, and nothing else
    assert provider.revocations == [{
        "token": token, "token_type_hint": "refresh_token",
        "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET}]
    assert oidc_rows(ada.id) == [] and not live(browser)
    assert not still_good(token)   # whoever holds a copy of it gets nothing for it now


def test_every_sign_in_of_the_account_is_revoked_and_nobody_elses(app, provider, admin):
    with console(app) as one, console(app) as two, console(app) as his:
        ada = signed_in(one, provider, admin)
        assert sso(two, provider, **ADA).headers["location"] == "/"
        bob = signed_in(his, provider, admin, BOB)
        hers, (other,) = kept(ada), kept(bob)
        assert len(set(hers)) == 2
        assert one.post("/api/auth/logout").status_code == 200
        assert sorted(revoked(provider)) == sorted(hers)
        assert still_good(other) and live(his)


# ─── an account that loses its sessions ────────────────────────────────────────


def _disable(admin, user):
    assert admin.patch(f"/api/users/{user.id}", json={"status": "disabled"}).status_code == 200


def _delete(admin, user):
    assert admin.delete(f"/api/users/{user.id}").status_code in (200, 204)


def _withdrawn_by_the_provider(admin, user):
    db = SessionLocal()
    try:
        assert users_service.disable_for_provider(db, db.get(User, user.id), "disabled")
    finally:
        db.close()


def _logout_notification(admin, user):
    db = SessionLocal()
    try:
        assert users_service.end_sessions_for_identity(db, ISSUER, ADA["sub"]) is not None
    finally:
        db.close()


@pytest.mark.parametrize("ended", [_disable, _delete, _withdrawn_by_the_provider,
                                   _logout_notification])
def test_an_account_that_loses_its_sessions_has_its_kept_tokens_revoked(
        app, provider, admin, ended):
    with console(app) as hers, console(app) as his:
        ada = signed_in(hers, provider, admin)
        bob = signed_in(his, provider, admin, BOB)
        (token,), (other,) = kept(ada), kept(bob)
        ended(admin, ada)
        assert revoked(provider) == [token]
        assert oidc_rows(ada.id) == [] and not live(hers)
        assert not still_good(token) and still_good(other)


# ─── time running out ──────────────────────────────────────────────────────────


def _lapse_the_sign_in(user):
    in_ledger(lambda db: db.query(OidcSession).filter(OidcSession.user_id == user.id).update(
        {"expires_at": datetime.now(UTC) - timedelta(seconds=1)}))


def _lapse_the_account(user):
    in_ledger(lambda db: db.query(User).filter(User.id == user.id).update(
        {"expires_at": datetime.now(UTC) - timedelta(seconds=1)}))


@pytest.mark.parametrize("lapse", [_lapse_the_sign_in, _lapse_the_account])
def test_the_periodic_pass_forgets_and_revokes_what_has_run_out_and_nothing_else(
        app, provider, admin, lapse):
    with console(app) as hers, console(app) as his:
        ada = signed_in(hers, provider, admin)
        bob = signed_in(his, provider, admin, BOB)
        (token,), (other,) = kept(ada), kept(bob)
        # (an account with no end date has not run out)
        in_ledger(lambda db: db.query(User).filter(User.id == bob.id).update(
            {"expires_at": None}))
        assert token_revocation.once() == 0 and revoked(provider) == []
        lapse(ada)
        assert token_revocation.once() == 1
        assert revoked(provider) == [token] and oidc_rows(ada.id) == []
        assert kept(bob) == [other] and still_good(other)
        assert token_revocation.once() == 0 and len(provider.revocations) == 1


def test_the_next_sign_in_of_anybody_also_forgets_and_revokes_what_has_run_out(
        app, provider, admin):
    with console(app) as hers, console(app) as his:
        ada = signed_in(hers, provider, admin)
        (token,) = kept(ada)
        _lapse_the_sign_in(ada)
        signed_in(his, provider, admin, BOB)
        assert revoked(provider) == [token] and oidc_rows(ada.id) == []


# ─── only what was really forgotten ────────────────────────────────────────────


def test_a_change_that_is_rolled_back_revokes_nothing(browser, provider, admin):
    ada = signed_in(browser, provider, admin)
    (token,) = kept(ada)
    db = SessionLocal()
    try:
        users_service.end_sessions(db, db.get(User, ada.id))
        db.rollback()
        db.commit()   # a later commit of the same session is not that change's
    finally:
        db.close()
    assert revoked(provider) == []
    assert kept(ada) == [token] and live(browser) and still_good(token)


def test_a_sign_in_that_kept_no_refresh_token_asks_the_provider_for_nothing(
        browser, provider, admin):
    provider.issue_refresh_tokens = False
    ada = signed_in(browser, provider, admin)
    assert [row.refresh_token for row in oidc_rows(ada.id)] == [None]
    assert browser.post("/api/auth/logout").status_code == 200
    assert revoked(provider) == []


# ─── never in the way of the sign-out ──────────────────────────────────────────


def test_the_sign_out_does_not_wait_for_the_provider(browser, provider, admin, monkeypatch):
    ada = signed_in(browser, provider, admin)
    (token,) = kept(ada)
    entered, release = threading.Event(), threading.Event()
    answer = provider.token_post

    def hanging(settings, url, form):
        entered.set()
        assert release.wait(20)
        return answer(settings, url, form)

    monkeypatch.setattr(oidc, "_token_post", hanging)
    assert browser.post("/api/auth/logout").status_code == 200
    assert entered.wait(10) and not live(browser)   # answered while the provider hangs
    assert provider.revocations == []
    release.set()
    assert revoked(provider) == [token]


def test_a_provider_that_cannot_be_asked_is_asked_once_and_the_change_stands(
        app, provider, admin, caplog, monkeypatch):
    """… and what could not be sent is still owed: it stays in the ledger's queue and the
    next pass sends it (dropped, the token would live on at the provider)."""
    with console(app) as one, console(app) as two:
        ada = signed_in(one, provider, admin)
        assert sso(two, provider, **ADA).headers["location"] == "/"
        tokens = kept(ada)
        assert len(tokens) == 2
        clock = [5000.0]
        monkeypatch.setattr(token_revocation.time, "monotonic", lambda: clock[0])
        provider.down = True
        caplog.set_level(logging.INFO)
        _disable(admin, ada)   # (one change, both sign-ins)
        token_revocation.drain()
        assert len(provider.revocations) == 1   # not once per token
        assert oidc_rows(ada.id) == [] and not live(one) and not live(two)
        assert "2 kept refresh token(s) not revoked at the provider yet" in caplog.text
        assert token_revocation.pending() == 2
        # the provider is back: the periodic pass sends what is owed, once the pause is over
        provider.down = False
        provider.revocations.clear()
        assert token_revocation.send_pending() == 0 and provider.revocations == []
        clock[0] += token_revocation.RETRY_AFTER_FAILURE_S
        assert token_revocation.send_pending() == 2
        assert sorted(form["token"] for form in provider.revocations) == sorted(tokens)
        assert token_revocation.pending() == 0
        assert not any(still_good(token) for token in tokens)


def test_what_is_owed_survives_a_restart_and_is_given_up_only_when_it_cannot_matter(
        app, provider, admin, caplog):
    """The queue is the ledger's: a process that stops right after the change leaves the
    rows; they are given up — with a WARNING — only once older than any refresh token can
    be at the provider."""
    with console(app) as hers:
        ada = signed_in(hers, provider, admin)
        (token,) = kept(ada)
        provider.down = True
        _disable(admin, ada)
        token_revocation.drain()
        assert token_revocation.pending() == 1
        token_revocation.reset()   # a new process knows nothing of the outage …
        provider.down = False
        provider.revocations.clear()
        assert token_revocation.send_pending() == 1   # … and finds the row
        assert [form["token"] for form in provider.revocations] == [token]

        # one that can never be sent
        assert admin.patch(f"/api/users/{ada.id}", json={"status": "active"}).status_code == 200
        assert sso(hers, provider, **ADA).headers["location"] == "/"
        provider.down = True
        _disable(admin, ada)
        token_revocation.drain()
        token_revocation.reset()

        def age(db):
            for row in db.query(PendingRevocation).all():
                row.created_at = datetime.now(UTC) - timedelta(
                    seconds=token_revocation.GIVE_UP_AFTER_S + 1)
        in_ledger(age)
        caplog.set_level(logging.WARNING)
        assert token_revocation.send_pending() == 0
        assert token_revocation.pending() == 0
        assert "gave up revoking 1 kept refresh token(s)" in caplog.text
        # no sooner than a token somebody keeps trading can still be renewed at the
        # provider: as long as a session there may last (thirty days)
        assert 30 * 86400 <= token_revocation.GIVE_UP_AFTER_S <= 32 * 86400


def test_after_an_outage_nothing_else_is_sent_to_the_provider_for_a_while(
        app, provider, admin, monkeypatch, caplog):
    """The changes queued behind the one that found the provider unreachable do not each
    wait out its timeout (think of a console being stopped during an outage)."""
    with console(app) as hers, console(app) as his:
        ada = signed_in(hers, provider, admin)
        bob = signed_in(his, provider, admin, BOB)
        (token,) = kept(bob)
        clock = [5000.0]
        monkeypatch.setattr(token_revocation.time, "monotonic", lambda: clock[0])
        provider.down = True
        _disable(admin, ada)
        token_revocation.drain()
        assert len(provider.revocations) == 1
        provider.down = False   # back — nobody knows yet
        caplog.set_level(logging.INFO)
        clock[0] += token_revocation.RETRY_AFTER_FAILURE_S - 0.01
        _disable(admin, bob)
        token_revocation.drain()
        assert len(provider.revocations) == 1 and still_good(token)
        assert "kept refresh token(s) not revoked yet" in caplog.text
        assert oidc_rows(bob.id) == [] and not live(his)   # the change itself stands
        # … and after that the provider is asked again, for everything still owed
        clock[0] += 0.01
        owed = kept_before = [form["token"] for form in provider.revocations]
        assert admin.patch(f"/api/users/{bob.id}", json={"status": "active"}).status_code == 200
        assert sso(his, provider, **BOB).headers["location"] == "/"
        (again,) = kept(bob)
        _disable(admin, bob)
        sent = revoked(provider)[1:]
        assert set(sent) == {*owed, token, again} and len(sent) == 3
        assert kept_before and not still_good(token) and not still_good(again)
        assert token_revocation.pending() == 0
        assert 5 <= token_revocation.RETRY_AFTER_FAILURE_S <= 120


def test_a_refusal_for_one_token_does_not_stop_the_others(app, provider, admin, caplog):
    with console(app) as one, console(app) as two:
        ada = signed_in(one, provider, admin)
        assert sso(two, provider, **ADA).headers["location"] == "/"
        tokens = kept(ada)
        provider.revocation_status = 400
        caplog.set_level(logging.INFO)
        _disable(admin, ada)
        assert sorted(revoked(provider)) == sorted(tokens)
        assert "0 of 2 kept refresh token(s) revoked" in caplog.text
        assert oidc_rows(ada.id) == []


def test_one_pass_asks_for_a_bounded_number_and_the_next_goes_on(
        app, provider, admin, monkeypatch):
    assert 0 < token_revocation.MAX_PER_PASS <= 50
    monkeypatch.setattr(token_revocation, "MAX_PER_PASS", 1)
    with console(app) as one, console(app) as two:
        ada = signed_in(one, provider, admin)
        assert sso(two, provider, **ADA).headers["location"] == "/"
        tokens = kept(ada)
        assert len(tokens) == 2
        _disable(admin, ada)
        assert len(revoked(provider)) == 1 and token_revocation.pending() == 1
        assert token_revocation.send_pending() == 1
        assert sorted(revoked(provider)) == sorted(tokens) and token_revocation.pending() == 0


def test_no_token_reaches_a_log_line(browser, provider, admin, caplog):
    caplog.set_level(logging.DEBUG)
    signed_in(browser, provider, admin)
    assert browser.post("/api/auth/logout").status_code == 200
    assert len(revoked(provider)) == 1
    assert "1 of 1 kept refresh token(s) revoked at the provider" in caplog.text
    for token in provider.refresh_tokens():
        assert token not in caplog.text
    assert CLIENT_SECRET not in caplog.text


# ─── a provider without a revocation endpoint: absent, and said so ─────────────


@pytest.fixture
def generic(monkeypatch, provider):
    monkeypatch.setenv("LAUNCHPAD_OIDC_PROVIDER", "generic")
    identity_provider.reset()
    yield provider
    identity_provider.reset()


@pytest.mark.parametrize("endpoint", [None, "http://idp.test/revoke", 7])
def test_a_provider_without_a_revocation_endpoint_is_not_asked_and_nothing_else_changes(
        generic, browser, admin, caplog, endpoint):
    """Also one whose metadata names an endpoint that is not an https address: it counts
    as absent — and is no reason to refuse people their sign-in."""
    generic.discovery_overrides = {"revocation_endpoint": endpoint}
    oidc.reset_cache()
    caplog.set_level(logging.INFO)
    ada = signed_in(browser, generic, admin)
    (token,) = kept(ada)
    assert browser.post("/api/auth/logout").status_code == 200
    assert revoked(generic) == []
    assert oidc_rows(ada.id) == [] and not live(browser)   # forgotten here all the same
    assert still_good(token)                               # … which is the degradation
    said = [r.getMessage() for r in caplog.records
            if r.getMessage().startswith("oidc: without token_revocation")]
    assert said == ["oidc: without token_revocation — "
                    + identity_provider.CONSEQUENCES["token_revocation"]]
    assert "stays valid at the provider" in said[0]
    assert "kept refresh token(s) revoked" not in caplog.text   # nothing was attempted


def test_whether_to_ask_is_the_adapters_answer_not_the_metadatas(
        generic, browser, admin, monkeypatch):
    """A provider's adapter may say it has no revocation the console should use, whatever
    its metadata lists."""
    class Without(identity_provider.GenericOidcProvider):
        def capabilities(self, settings, metadata):
            return dataclasses.replace(super().capabilities(settings, metadata),
                                       token_revocation=False)

    monkeypatch.setitem(identity_provider._ADAPTERS, "generic", Without())
    ada = signed_in(browser, generic, admin)
    (token,) = kept(ada)
    assert oidc.provider(get_settings()).revocation_endpoint
    assert browser.post("/api/auth/logout").status_code == 200
    assert revoked(generic) == [] and oidc_rows(ada.id) == [] and still_good(token)


def test_a_provider_with_the_endpoint_is_asked_whichever_adapter_it_has(
        generic, browser, admin, caplog):
    caplog.set_level(logging.INFO)
    ada = signed_in(browser, generic, admin)
    (token,) = kept(ada)
    assert browser.post("/api/auth/logout").status_code == 200
    assert revoked(generic) == [token]
    assert "without token_revocation" not in caplog.text


def test_revocation_answers_for_itself_and_never_raises(provider, app):
    settings = get_settings()
    assert oidc.revoke_refresh_token(settings, "no-such-token") is True   # RFC 7009 §2.2
    provider.revocation_status = 503
    assert oidc.revoke_refresh_token(settings, "x") is None
    provider.revocation_status = 401
    assert oidc.revoke_refresh_token(settings, "x") is False
    provider.down = True
    assert oidc.revoke_refresh_token(settings, "x") is None
    oidc.reset_cache()   # … and when not even its metadata can be had
    assert oidc.revoke_refresh_token(settings, "x") is None


# ─── the periodic pass ─────────────────────────────────────────────────────────


def test_the_pass_runs_only_with_unified_sign_in_and_once_per_process(app, monkeypatch):
    sweep = token_revocation.Sweep()
    monkeypatch.setattr(sweep, "INTERVAL_S", 3600.0)
    without = get_settings().model_copy(update={"oidc_issuer": ""})
    assert sweep.start(without) is False
    assert sweep.start(get_settings()) is True
    try:
        assert sweep.start(get_settings()) is False
    finally:
        sweep.stop()
    assert 60 <= token_revocation.Sweep.INTERVAL_S <= 900


def test_the_pass_does_its_work_on_its_own_thread_and_survives_a_bad_one(
        app, browser, provider, admin, monkeypatch):
    ada = signed_in(browser, provider, admin)
    (token,) = kept(ada)
    _lapse_the_sign_in(ada)
    passes: list[int] = []
    real = token_revocation.once

    def once() -> int:
        passes.append(len(passes))
        if len(passes) == 1:
            raise RuntimeError("the ledger was busy")
        return real()

    monkeypatch.setattr(token_revocation, "once", once)
    sweep = token_revocation.Sweep()
    monkeypatch.setattr(sweep, "INTERVAL_S", 0.05)
    assert sweep.start(get_settings()) is True
    try:
        deadline = datetime.now(UTC) + timedelta(seconds=10)
        while oidc_rows(ada.id) and datetime.now(UTC) < deadline:
            threading.Event().wait(0.05)
    finally:
        sweep.stop()
    assert len(passes) >= 2 and oidc_rows(ada.id) == []
    assert revoked(provider) == [token]


def test_the_hub_starts_the_pass_with_its_other_background_work(monkeypatch, app):
    started = []
    monkeypatch.setattr(token_revocation.sweep, "start",
                        lambda settings: started.append(settings.oidc_issuer))
    with TestClient(create_app(resume_jobs=True)):
        pass
    assert started == [oidc_fakes.ISSUER]
