"""The credential as a kept sign-in: its refresh token is kept alive at the provider, and
the tokens of a provider session are revoked when the console's LAST record of that session
goes — every path (`users.forget_kept`, `services/token_revocation.py`,
`api_access.keep_alive`; the table in `docs/cn/interfaces/api-access.md` §7).

The fake provider revokes token by token; the platform's Keycloak ends the whole provider
session with any one of them (measured). Both are covered by the same rule: nothing is
sent while another record of the session is in use, and everything is sent in the end.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

import pytest

from app.core.config import get_settings
from app.core.db import SessionLocal
from app.core.errors import AppError
from app.models.ledger import OidcSession, PendingRevocation, User
from app.services import api_access, coa_delegation, identity_provider, oidc, token_revocation
from app.services import users as users_service
from tests.api_access.conftest import (
    ADA,
    BOB,
    approve,
    console,
    console_credential,
    credentials,
    kept_token,
    me,
    owed,
    revoked,
    signed_in,
    sso,
    start,
)
from tests.coa_delegation.conftest import oidc_rows


def web_tokens(user_id: str) -> list[str | None]:
    return [coa_delegation.unseal(row.refresh_token, get_settings())
            for row in oidc_rows(user_id)]


def lapse_console_sign_ins() -> int:
    """The console sign-ins' eight hours run out and the periodic pass forgets them."""
    db = SessionLocal()
    try:
        for row in db.query(OidcSession).all():
            row.expires_at = datetime(2020, 1, 1, tzinfo=UTC)
        db.commit()
    finally:
        db.close()
    return token_revocation.once()


def still_good(provider, token: str | None) -> bool:
    return token in provider.refresh_tokens()


@pytest.fixture
def pair(app, provider, admin):
    """Ada: a console sign-in and a credential confirmed from the same browser — one
    provider session (`sid-a`), two records, two refresh tokens."""
    with console(app) as hers:
        ada = signed_in(hers, provider, admin)
        got = console_credential(hers, provider)
        (web,) = web_tokens(ada.id)
        (row,) = credentials(ada.id)
        assert row.idp_session_id == oidc_rows(ada.id)[0].idp_session_id == ADA["sid"]
        yield {"client": hers, "ada": ada, "token": got["token"], "id": got["id"],
               "web": web, "own": kept_token(row)}


# ─── the console sign-in lapses first ──────────────────────────────────────────


def test_a_lapsed_console_sign_in_is_forgotten_but_not_revoked_while_a_credential_uses_the_session(
        pair, provider, program):
    """The lapse does not revoke the console's token: that would end the provider
    session and, with it, the credential made an hour ago."""
    assert lapse_console_sign_ins() == 1
    assert oidc_rows(pair["ada"].id) == []                     # forgotten: nothing uses it
    assert revoked(provider) == []                             # … and nothing was sent
    assert owed(held=True) == [pair["web"]] and owed() == []   # it waits, still sealed
    assert me(program, pair["token"]).status_code == 200
    assert still_good(provider, pair["own"])


@pytest.mark.parametrize("ending", ["deleted", "seven_days", "three_idle_days",
                                    "delete_all", "account_expired"])
def test_when_the_credential_goes_too_everything_of_the_session_is_revoked(
        pair, provider, program, clock, admin, ending):
    lapse_console_sign_ins()
    if ending == "deleted":
        assert pair["client"].delete(f"/api/auth/api-credentials/{pair['id']}").status_code == 200
    elif ending == "delete_all":
        assert pair["client"].delete("/api/auth/api-credentials").json() == {"deleted": 1}
    elif ending == "seven_days":
        for _ in range(7):
            clock.forward(days=1)
            me(program, pair["token"])
        assert me(program, pair["token"]).status_code == 401   # found dead where it is used
    elif ending == "three_idle_days":
        clock.forward(days=3, seconds=5)
        assert token_revocation.once() == 1                    # … or by the periodic pass
    else:
        assert admin.patch(f"/api/users/{pair['ada'].id}",
                           json={"expires_at": "2020-01-01T00:00:00Z"}).status_code == 200
        assert token_revocation.once() == 1
    assert credentials() == []
    sent = revoked(provider)
    assert pair["web"] in sent and len(sent) == 2   # the one that waited, and its own
    assert not any(still_good(provider, token) for token in sent)
    assert owed() == [] and owed(held=True) == []


# ─── the credential goes first ─────────────────────────────────────────────────


def test_a_credential_that_ends_while_the_console_session_lives_waits_for_it(pair, provider):
    """The other way round: deleting the credential must not sign the person out of the
    console (at Keycloak a revocation would end the session the console is using)."""
    assert pair["client"].delete(f"/api/auth/api-credentials/{pair['id']}").status_code == 200
    assert revoked(provider) == [] and owed(held=True) == [pair["own"]]
    assert pair["client"].get("/api/auth/status").json()["authenticated"] is True
    assert coa_delegation.user_token(pair["ada"].id) is not None   # the console's still trades
    assert lapse_console_sign_ins() == 1
    sent = revoked(provider)
    assert len(sent) == 2 and pair["own"] in sent
    assert owed() == [] and owed(held=True) == []


# ─── everything at once ────────────────────────────────────────────────────────


def _sign_out(pair, admin, provider):
    assert pair["client"].post("/api/auth/logout").status_code == 200


def _logout_notification(pair, admin, provider):
    assert pair["client"].post(
        "/api/auth/oidc/backchannel-logout",
        data={"logout_token": provider.logout_token(sub=ADA["sub"], sid=ADA["sid"])},
    ).status_code == 200


def _disabled(pair, admin, provider):
    assert admin.patch(f"/api/users/{pair['ada'].id}",
                       json={"status": "disabled"}).status_code == 200


def _deleted(pair, admin, provider):
    assert admin.delete(f"/api/users/{pair['ada'].id}").status_code in (200, 204)


def _withdrawn(pair, admin, provider):
    db = SessionLocal()
    try:
        assert users_service.disable_for_provider(db, db.get(User, pair["ada"].id), "disabled")
    finally:
        db.close()


@pytest.mark.parametrize("ended", [_sign_out, _logout_notification, _disabled, _deleted,
                                   _withdrawn])
@pytest.mark.parametrize("console_lapsed_first", [False, True])
def test_what_ends_the_accounts_sessions_revokes_every_token_of_them(
        pair, provider, admin, program, ended, console_lapsed_first):
    if console_lapsed_first and ended is not _sign_out:
        lapse_console_sign_ins()                # one token already waits in the queue
    ended(pair, admin, provider)
    assert credentials() == [] and oidc_rows(pair["ada"].id) == []
    sent = revoked(provider)
    assert sorted(sent) == sorted([pair["web"], pair["own"]])
    assert not any(still_good(provider, token) for token in sent)
    assert owed() == [] and owed(held=True) == []
    assert me(program, pair["token"]).status_code == 401


def test_nobody_elses_tokens_are_touched(app, provider, admin, program):
    with console(app) as hers, console(app) as his:
        signed_in(hers, provider, admin)
        bob = signed_in(his, provider, admin, BOB)
        console_credential(hers, provider)
        bobs = console_credential(his, provider, BOB)["token"]
        assert hers.post("/api/auth/logout").status_code == 200
        sent = revoked(provider)
        (bob_row,) = credentials(bob.id)
        assert kept_token(bob_row) not in sent and web_tokens(bob.id)[0] not in sent
        assert me(program, bobs).status_code == 200


# ─── records that share nothing, and two console sign-ins of one browser ───────


def test_a_record_without_a_provider_session_is_revoked_at_once(app, provider, admin):
    with console(app) as hers:
        ada = signed_in(hers, provider, admin, {**ADA, "sid": None})
        assert sso(hers, provider, **{**ADA, "sid": None}).headers["location"] == "/"
        first, second = web_tokens(ada.id)
        db = SessionLocal()
        try:
            row = db.query(OidcSession).order_by(OidcSession.created_at).first()
            row.expires_at = datetime(2020, 1, 1, tzinfo=UTC)
            db.commit()
        finally:
            db.close()
        assert token_revocation.once() == 1
        assert revoked(provider) == [first] and owed(held=True) == []
        assert still_good(provider, second)


def test_two_console_sign_ins_of_one_provider_session(app, provider, admin):
    """The same rule without any credential: the first of two console sign-ins of one
    browser lapses — its token waits for the second (revoked at once, it would end at
    Keycloak the session the second sign-in is using)."""
    with console(app) as one, console(app) as two:
        ada = signed_in(one, provider, admin)
        assert sso(two, provider, **ADA).headers["location"] == "/"
        first, second = web_tokens(ada.id)
        db = SessionLocal()
        try:
            row = db.query(OidcSession).order_by(OidcSession.created_at).first()
            row.expires_at = datetime(2020, 1, 1, tzinfo=UTC)
            db.commit()
        finally:
            db.close()
        assert token_revocation.once() == 1
        assert revoked(provider) == [] and owed(held=True) == [first]
        assert coa_delegation.user_token(ada.id) is not None   # the second one's still trades
        (second,) = web_tokens(ada.id)                          # (the trade returned a new one)
        assert lapse_console_sign_ins() == 1
        assert sorted(revoked(provider)) == sorted([first, second])


# ─── the queue is the ledger's ─────────────────────────────────────────────────


def test_a_rolled_back_change_holds_and_revokes_nothing(pair, provider):
    db = SessionLocal()
    try:
        users_service.forget_kept(db, credentials=db.query(api_access.ApiCredential).all())
        db.rollback()
    finally:
        db.close()
    assert len(credentials()) == 1 and owed() == [] and owed(held=True) == []
    assert revoked(provider) == []


def test_a_token_that_waited_longer_than_it_can_live_is_dropped_quietly(pair, provider, caplog):
    lapse_console_sign_ins()
    db = SessionLocal()
    try:
        for row in db.query(PendingRevocation).all():
            row.created_at = datetime.now(UTC) - timedelta(
                seconds=token_revocation.GIVE_UP_AFTER_S + 1)
        db.commit()
    finally:
        db.close()
    assert token_revocation.send_pending() == 0
    assert owed(held=True) == [] and revoked(provider) == []
    assert "gave up" not in caplog.text          # nobody was waiting for that one


def test_the_provider_is_down_when_the_last_record_goes_then_back(pair, provider, monkeypatch):
    clock = [9000.0]
    monkeypatch.setattr(token_revocation.time, "monotonic", lambda: clock[0])
    lapse_console_sign_ins()
    provider.down = True
    assert pair["client"].delete("/api/auth/api-credentials").json() == {"deleted": 1}
    token_revocation.drain()
    assert sorted(owed()) == sorted([pair["web"], pair["own"]])    # owed, on the ledger
    provider.down = False
    provider.revocations.clear()
    clock[0] += token_revocation.RETRY_AFTER_FAILURE_S
    assert token_revocation.once() == 0                            # the periodic pass …
    assert sorted(revoked(provider)) == sorted([pair["web"], pair["own"]])
    assert owed() == []


# ─── keep-alive ────────────────────────────────────────────────────────────────


def test_the_kept_token_is_traded_before_the_provider_forgets_it(pair, provider, program, clock):
    """The provider's refresh tokens are good for eight hours after they were issued
    (measured); a credential nobody uses for a weekend must still work on Monday."""
    assert api_access.keep_alive() == 0                 # minutes old: nothing to do
    clock.forward(hours=2, seconds=1)
    provider.refreshes.clear()
    assert api_access.keep_alive() == 1
    assert [form["refresh_token"] for form in provider.refreshes] == [pair["own"]]
    assert provider.refreshes[0]["scope"] == oidc.SCOPES   # the delegated audience alone
    (row,) = credentials()
    assert kept_token(row) not in (None, pair["own"])       # the one the trade returned
    assert row.last_used_at is None                         # keeping alive is not a use
    assert api_access.keep_alive() == 0
    settings = get_settings()
    assert settings.api_access_keepalive_seconds == 2 * 3600 <= 6 * 3600 < 8 * 3600


def test_keeping_alive_does_not_keep_an_idle_credential(pair, provider, clock):
    for _ in range(40):                                 # every two hours for three days
        clock.forward(hours=2)
        token_revocation.once()
    assert credentials() == []                          # idle for three days: gone


def test_a_refusal_during_keep_alive_ends_the_credential(pair, provider, program, clock):
    """Signed out at the provider, disabled there, or the back end was down for longer
    than a refresh token lives: the next pass finds out and the credential is over."""
    clock.forward(hours=3)
    provider._refresh.pop(pair["own"])                  # noqa: SLF001
    assert api_access.keep_alive() == 0
    assert credentials() == []
    assert me(program, pair["token"]).status_code == 401
    assert pair["client"].get("/api/auth/status").json()["authenticated"] is True


def test_an_outage_during_keep_alive_loses_nothing(pair, provider, program, clock):
    clock.forward(hours=3)
    provider.down = True
    assert api_access.keep_alive() == 0
    provider.down = False
    (row,) = credentials()
    assert kept_token(row) == pair["own"]
    assert api_access.keep_alive() == 1
    assert me(program, pair["token"]).status_code == 200


def test_a_token_sealed_under_another_secret_ends_the_credential(pair, clock, monkeypatch):
    from app.routers import auth

    clock.forward(hours=3)
    monkeypatch.setenv("LAUNCHPAD_SESSION_SECRET", "another-secret-for-this-test")
    get_settings.cache_clear()
    auth.reset_session_secret_cache()
    try:
        assert api_access.keep_alive() == 0
        assert credentials() == []
    finally:
        monkeypatch.delenv("LAUNCHPAD_SESSION_SECRET")
        get_settings.cache_clear()
        auth.reset_session_secret_cache()


def test_without_a_token_to_keep_there_is_nothing_to_trade(pair, provider, clock, monkeypatch):
    clock.forward(hours=3)
    monkeypatch.setenv("LAUNCHPAD_OIDC_PROVIDER", "generic")
    get_settings.cache_clear()
    identity_provider.reset()
    try:
        provider.refreshes.clear()
        assert api_access.keep_alive() == 0 and provider.refreshes == []
    finally:
        monkeypatch.delenv("LAUNCHPAD_OIDC_PROVIDER")
        get_settings.cache_clear()
        identity_provider.reset()


def test_the_periodic_pass_does_all_of_it(pair, provider, clock):
    """One pass: forget what lapsed, keep the rest alive, send what is owed."""
    clock.forward(hours=3)
    db = SessionLocal()
    try:
        for row in db.query(OidcSession).all():
            row.expires_at = datetime(2020, 1, 1, tzinfo=UTC)
        db.commit()
    finally:
        db.close()
    provider.refreshes.clear()
    assert token_revocation.once() == 1                 # the console sign-in lapsed
    assert len(provider.refreshes) == 1                 # the credential was kept alive
    assert owed(held=True) == [pair["web"]] and revoked(provider) == []
    assert token_revocation.sweep.INTERVAL_S == 300.0


# ─── what a refused token ends ─────────────────────────────────────────────────
#
# The provider refuses a refresh token either because the person's session is over there
# (ended, signed out, disabled) or because that ONE token ran out (unused too long, or its
# sign-in past the provider's own maximum). Only the first is about the person.


def _coa_token(ada):
    return coa_delegation.user_token(ada.id, get_settings())


@pytest.mark.parametrize("said", ["Token is not active", "Client session not active",
                                  "Session doesn't have required client"])
def test_a_console_token_that_ran_out_at_the_provider_ends_nothing_else(pair, provider, program,
                                                                        monkeypatch, said):
    """A console sign-in near the end of a long provider session finds its refresh token
    refused. That ends neither the account's sessions nor its credentials: Keycloak has
    three ways of saying that a token is of no use while the person's session there is
    alive (the third: the session holds nothing of this client any more)."""
    provider.lapsed_says = said
    asked: list[str] = []
    monkeypatch.setattr("app.services.idp_directory.reconcile_in_background",
                        lambda user_id, settings=None: asked.append(user_id) or True)
    ada, hers = pair["ada"], pair["client"]
    provider.lapsed.add(pair["web"])
    for _again in range(2):  # the turn after it finds nothing to ask with: the same answer
        with pytest.raises(AppError) as refused:
            _coa_token(ada)
        assert (refused.value.code, refused.value.status_code) == ("auth.sign_in_again", 401)
    assert asked == [ada.id, ada.id]  # the directory is still asked about the person
    assert web_tokens(ada.id) == [None]  # that token is forgotten …
    assert hers.get("/api/auth/status").json()["authenticated"] is True  # … the session not
    assert me(program, pair["token"]).status_code == 200  # nor the credential
    assert [row.id for row in credentials(ada.id)] == [pair["id"]]
    # signing in again is all it takes
    sso(hers, provider, **ADA)
    assert _coa_token(ada) is not None


@pytest.mark.parametrize("said", ["Session not active", "User disabled", "Something new", None])
def test_a_refusal_about_the_person_or_one_nobody_can_place_ends_everything(
        pair, provider, program, monkeypatch, said):
    """A refusal that is about the person ends the account's sessions and credentials;
    so does, read cautiously, whatever the adapter does not know."""
    ada, hers = pair["ada"], pair["client"]
    answer = {"error": "invalid_grant", **({"error_description": said} if said else {})}
    monkeypatch.setattr(oidc, "_token_post", lambda settings, url, form: (400, answer))
    with pytest.raises(AppError) as refused:
        _coa_token(ada)
    assert refused.value.code == "auth.sign_in_again"
    assert hers.get("/api/auth/status").json()["authenticated"] is False
    assert me(program, pair["token"]).status_code == 401 and credentials(ada.id) == []


def test_a_credentials_own_token_running_out_ends_that_credential_only(pair, provider, program):
    ada, hers = pair["ada"], pair["client"]
    other = console_credential(hers, provider, name="second")
    provider.lapsed.add(pair["own"])
    with pytest.raises(AppError) as refused:
        coa_delegation.user_token(ada.id, get_settings(), credential=pair["id"])
    assert refused.value.code == "auth.sign_in_again"
    assert [row.id for row in credentials(ada.id)] == [other["id"]]
    assert hers.get("/api/auth/status").json()["authenticated"] is True
    assert _coa_token(ada) is not None  # the console sign-in's own token is untouched


def test_only_keycloaks_own_words_for_a_lapsed_token_count():
    keycloak = identity_provider.KeycloakProvider()
    for said in ("Token is not active", "Client session not active",
                 "Session doesn't have required client"):
        assert keycloak.token_lapsed(said) is True
    for said in ("Session not active", "User disabled", "Stale token", "token is not active",
                 "Session doesn't have required Client", "", None):
        assert keycloak.token_lapsed(said) is False
    assert identity_provider.GenericOidcProvider().token_lapsed("Token is not active") is False


# ─── what a confirmation asks the provider for ─────────────────────────────────


def test_a_confirmation_asks_for_the_consoles_own_scopes_only(app, provider, admin, monkeypatch):
    """A sign-in adds the optional scope that lets the data pages' token be had; a
    credential's sign-in does not, so the token it keeps can never be traded for one
    COA's entry accepts (a refresh yields no scope its sign-in lacked)."""
    monkeypatch.setenv("LAUNCHPAD_COA_CONSOLE_SCOPE", "coa-console")
    get_settings.cache_clear()
    provider.scope_audiences = {"coa-console": "coa-console"}
    oidc.reset_cache()
    try:
        with console(app) as hers:
            signed_in(hers, provider, admin)
            assert "coa-console" in provider.last_authorization["scope"].split()
            asked = hers.post("/api/auth/api-credentials",
                              json={"name": "notebook", "workspace_id": "default"})
            provider.authorize(asked.json()["redirect"], **ADA)
            assert provider.last_authorization["scope"] == oidc.SCOPES
            assert (provider.last_authorization["prompt"],
                    provider.last_authorization["max_age"]) == ("login", "0")
    finally:
        get_settings.cache_clear()


# ─── a revocation that is sent late ────────────────────────────────────────────


def test_a_late_revocation_does_not_end_a_sign_in_made_since(app, provider, admin, monkeypatch):
    """A token is queued when the console keeps nothing else of
    its provider session, the provider cannot be asked, and before the retry the person
    signs in again — in the same browser that is the same provider session. Revoking the
    old token then would end the new sign-in (one revoked token ends its whole session
    at the provider). The retry aims again: the token waits for the new record."""
    clock = [9000.0]
    monkeypatch.setattr(token_revocation.time, "monotonic", lambda: clock[0])
    with console(app) as hers:
        ada = signed_in(hers, provider, admin)
        (old,) = web_tokens(ada.id)
        provider.down = True
        assert hers.post("/api/auth/logout").status_code == 200  # the last record of sid-a
        token_revocation.drain()
        assert owed() == [old] and owed(held=True) == []
        provider.down = False
        provider.revocations.clear()
        sso(hers, provider, **ADA)  # signed in again: the same provider session
        clock[0] += token_revocation.RETRY_AFTER_FAILURE_S
        assert token_revocation.send_pending() == 0
        assert revoked(provider) == []  # not sent …
        assert owed() == [] and owed(held=True) == [old]  # … it waits for the session
        assert coa_delegation.user_token(ada.id, get_settings()) is not None
        (new,) = web_tokens(ada.id)
        # the new sign-in goes: now both are revoked
        assert hers.post("/api/auth/logout").status_code == 200
        assert {old, new} <= set(revoked(provider)) and owed(held=True) == []


@pytest.mark.parametrize("kept_by", ["credential", "confirmed_pairing"])
def test_a_late_revocation_waits_for_whatever_the_console_keeps_of_the_session(
        app, provider, admin, program, monkeypatch, kept_by):
    """The record that keeps the provider session need not be a console sign-in: by the
    time the retry comes, the new sign-in has lapsed and what the console still keeps of
    `sid-a` is an access credential — or a confirmed pairing its program has yet to
    collect. Revoking the old token then would end exactly that."""
    clock = [9000.0]
    monkeypatch.setattr(token_revocation.time, "monotonic", lambda: clock[0])
    with console(app) as hers:
        ada = signed_in(hers, provider, admin)
        (old,) = web_tokens(ada.id)
        provider.down = True
        assert hers.post("/api/auth/logout").status_code == 200
        token_revocation.drain()
        assert owed() == [old]
        provider.down = False
        provider.revocations.clear()
        sso(hers, provider, **ADA)  # the same browser: the same provider session
        if kept_by == "credential":
            console_credential(hers, provider)
        else:
            approve(hers, provider, start(program)["user_code"])
        (new,) = web_tokens(ada.id)
        assert lapse_console_sign_ins() == 1  # the sign-in's eight hours; nothing is sent yet
        assert oidc_rows(ada.id) == [] and revoked(provider) == []
        clock[0] += token_revocation.RETRY_AFTER_FAILURE_S
        assert token_revocation.send_pending() == 0
        assert revoked(provider) == []  # neither the old one nor the lapsed one
        assert owed() == [] and sorted(owed(held=True)) == sorted([old, new])


def test_a_late_revocation_that_cannot_be_aimed_is_not_sent(app, provider, admin, monkeypatch,
                                                            caplog):
    """A record without a provider session (`sid`): at the moment it is forgotten it is
    revoked; a retry later cannot know what else it would end and does not
    happen — unused, the token is dead on its own eight hours after it was issued."""
    clock = [9000.0]
    monkeypatch.setattr(token_revocation.time, "monotonic", lambda: clock[0])
    with console(app) as hers:
        ada = signed_in(hers, provider, admin, {**ADA, "sid": None})
        (old,) = web_tokens(ada.id)
        provider.down = True
        assert hers.post("/api/auth/logout").status_code == 200
        token_revocation.drain()
        assert owed() == [old]
        provider.down = False
        provider.revocations.clear()
        clock[0] += token_revocation.RETRY_AFTER_FAILURE_S
        caplog.set_level(logging.WARNING, logger="launchpad.oidc")
        assert token_revocation.send_pending() == 0
        assert revoked(provider) == [] and owed() == [] and owed(held=True) == []
        assert "was not revoked late" in caplog.text
