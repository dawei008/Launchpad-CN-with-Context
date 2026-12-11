"""A person's `/v1` access credential: asked for in the console, what it stands for, and
everything that ends it (`services/api_access.py`, `docs/cn/interfaces/api-access.md`)."""

from __future__ import annotations

import hashlib
import logging
import time
from datetime import timedelta

import pytest

from app.core.config import get_settings
from app.core.db import SessionLocal
from app.models.ledger import ApiCredential, User
from app.services import api_access
from app.services import users as users_service
from tests.api_access.conftest import (
    ADA,
    BOB,
    PAGE,
    WS,
    approve,
    ask,
    console,
    console_credential,
    credentials,
    kept_token,
    me,
    paired,
    pairings,
    poll,
    reauth,
    resumed,
    signed_in,
    sso,
    start,
    user_of,
)
from tests.oidc_fakes import ISSUER

DAY = 86400


# ─── asking for one ────────────────────────────────────────────────────────────


def test_a_credential_is_opaque_stored_as_a_hash_and_shown_once(browser, provider, admin, program):
    ada = signed_in(browser, provider, admin)
    got = console_credential(browser, provider)
    token = got["token"]
    assert token.startswith("lpat_") and len(token) >= 40
    (row,) = credentials(ada.id)
    assert row.token_hash == hashlib.sha256(token.encode()).hexdigest()
    assert token not in repr(vars(row)) and row.prefix == token[:9] + "…"
    assert got["name"] == "notebook" and got["origin"] == "console" and got["workspace_id"] == WS
    # the list never has it again
    listed = browser.get("/api/auth/api-credentials").json()
    assert [c["id"] for c in listed["credentials"]] == [row.id]
    assert token not in str(listed) and "token" not in listed["credentials"][0]
    assert listed["available"] is True
    assert listed["policy"] == {"ttl_seconds": 7 * DAY, "idle_seconds": 3 * DAY,
                                "max_per_user": 10, "calls_per_minute": 60}
    # … and it is that person, in that environment
    who = me(program, token).json()
    assert who["kind"] == "user" and who["username"] == "ada" and who["workspace_id"] == WS
    assert who["credential_id"] == row.id


def test_the_password_is_entered_again_and_only_then_is_there_a_credential(
        browser, provider, admin):
    """A console session alone gets nothing: the request leaves for the provider with
    `prompt=login` and `max_age=0`, and until the answer comes back nothing can be
    collected."""
    ada = signed_in(browser, provider, admin)
    asked = ask(browser)
    assert asked.status_code == 200 and set(asked.json()) == {"redirect"}
    assert asked.headers["cache-control"] == "no-store"
    assert credentials(ada.id) == []
    refused = browser.post("/api/auth/api-credentials/collect")
    assert refused.status_code == 409 and refused.json()["code"] == "api_access.not_confirmed"
    assert credentials(ada.id) == []
    # (the first collect spent the cookie; ask again and look at the request it makes)
    asked = ask(browser)
    provider.authorize(asked.json()["redirect"], **ADA)
    assert provider.last_authorization["prompt"] == "login"
    assert provider.last_authorization["max_age"] == "0"


REFUSED = "error=api_access.password_not_entered"


def test_an_old_authentication_is_not_a_confirmation(browser, provider, admin):
    """The ID token must say the password was entered AFTER the request was made: a
    provider that answered from its existing session (an `auth_time` from before) is not
    believed."""
    ada = signed_in(browser, provider, admin)
    asked = ask(browser)
    back = reauth(browser, provider, asked.json()["redirect"], auth_time=int(time.time()) - 120)
    assert back.headers["location"] == f"{PAGE}?view=issued&{REFUSED}"
    assert browser.post("/api/auth/api-credentials/collect").status_code == 409
    assert credentials(ada.id) == []


def test_right_after_signing_in_the_password_is_still_asked_for(browser, provider, admin,
                                                                program):
    """The address the console answers a confirmation with asks for the password with
    `prompt=login` and `max_age=0` — parameters in the browser's hands. Without them the
    provider answers from its session, and that answer does not pass as "entered just
    now", however soon after a sign-in: the authentication of the sign-in is not a new
    one."""
    ada = signed_in(browser, provider, admin)  # the password was entered this very second
    opened = start(program)
    asked = browser.post(f"/api/auth/pairings/{opened['user_code']}/approve",
                         json={"workspace_id": WS})
    back = resumed(browser, provider, asked.json()["redirect"])
    assert back.headers["location"] == f"{PAGE}?view=pair&{REFUSED}"
    assert poll(program, opened["device_code"]).status_code == 202  # still waiting
    assert credentials(ada.id) == []
    # the same pairing, the password entered this time
    assert approve(browser, provider, opened["user_code"]).headers["location"].endswith(
        "confirmed=1")
    assert poll(program, opened["device_code"]).status_code == 200


def test_a_credential_asked_for_in_the_console_needs_the_password_too(browser, provider, admin):
    ada = signed_in(browser, provider, admin)
    asked = ask(browser)
    back = resumed(browser, provider, asked.json()["redirect"])
    assert back.headers["location"] == f"{PAGE}?view=issued&{REFUSED}"
    assert browser.post("/api/auth/api-credentials/collect").status_code == 409
    assert credentials(ada.id) == []


def test_the_password_entered_for_one_confirmation_does_not_confirm_the_next(
        browser, provider, admin, program):
    """Each confirmation is its own authentication: the one made for the first pairing —
    seconds ago, and after the console session began — is refused for the second."""
    ada = signed_in(browser, provider, admin)
    first = paired(program, browser, provider)
    second = start(program, client_name="another program")
    asked = browser.post(f"/api/auth/pairings/{second['user_code']}/approve",
                         json={"workspace_id": WS})
    back = resumed(browser, provider, asked.json()["redirect"])
    assert back.headers["location"] == f"{PAGE}?view=pair&{REFUSED}"
    assert poll(program, second["device_code"]).status_code == 202
    assert [row.id for row in credentials(ada.id)] == [first["credential_id"]]


def test_an_authentication_the_console_never_saw_is_measured_against_the_request(
        browser, provider, admin, program):
    """The person entered their password for ANOTHER application of the provider a moment
    ago: nothing here recorded it, so "later than what the console has seen" says
    nothing. It is refused because it was already older than the request when the
    provider issued the token — by the provider's own clock against the request's age
    on ours, no allowance for the two clocks differing."""
    ada = signed_in(browser, provider, admin)
    db = SessionLocal()
    try:
        db.get(User, ada.id).idp_auth_time = None  # as if nothing had been seen
        db.commit()
    finally:
        db.close()
    provider._authenticated["sub-ada"] = int(time.time()) - 3  # elsewhere, 3 seconds ago
    opened = start(program)
    asked = browser.post(f"/api/auth/pairings/{opened['user_code']}/approve",
                         json={"workspace_id": WS})
    back = resumed(browser, provider, asked.json()["redirect"])
    assert back.headers["location"] == f"{PAGE}?view=pair&{REFUSED}"
    assert poll(program, opened["device_code"]).status_code == 202


def test_a_sign_in_and_every_confirmation_record_when_the_password_was_entered(
        browser, provider, admin):
    ada = signed_in(browser, provider, admin)
    at_sign_in = user_of("sub-ada").idp_auth_time
    assert at_sign_in == provider._authenticated["sub-ada"]
    console_credential(browser, provider)
    assert user_of("sub-ada").idp_auth_time == provider._authenticated["sub-ada"] > at_sign_in
    # the latest one, claimed once: the same moment again is not later, an earlier one
    # never is, and nothing that is not a time
    db = SessionLocal()
    try:
        latest = user_of("sub-ada").idp_auth_time
        for offered in (latest, latest - 1, None, True, "now"):
            assert users_service.claim_authentication(db, ada.id, offered) is False
        assert users_service.claim_authentication(db, ada.id, latest + 1) is True
        assert users_service.claim_authentication(db, ada.id, latest + 1) is False
    finally:
        db.close()


def test_only_the_confirmation_under_way_for_a_request_is_answered(browser, provider, admin,
                                                                   program):
    """The pairing remembers the one confirmation it is waiting for. Pressing confirm
    again replaces it: the answer to the earlier request — even a password really entered
    for it — confirms nothing, and each request is answered once."""
    ada = signed_in(browser, provider, admin)
    opened = start(program)

    def press() -> tuple[str, str]:
        asked = browser.post(f"/api/auth/pairings/{opened['user_code']}/approve",
                             json={"workspace_id": WS})
        return asked.json()["redirect"], browser.cookies.get("launchpad_api_confirm")

    earlier, earlier_cookie = press()
    later, later_cookie = press()
    assert earlier_cookie != later_cookie
    browser.cookies.set("launchpad_api_confirm", earlier_cookie, path="/api/auth")
    stale = reauth(browser, provider, earlier)
    assert stale.headers["location"].endswith("error=api_access.confirmation_replaced")
    assert poll(program, opened["device_code"]).status_code == 202
    assert [row.confirm_hash is not None for row in pairings()] == [True]  # the later one waits
    browser.cookies.set("launchpad_api_confirm", later_cookie, path="/api/auth")
    assert reauth(browser, provider, later).headers["location"].endswith("confirmed=1")
    # answered: the same request a second time, with another password entry, is spent
    browser.cookies.set("launchpad_api_confirm", later_cookie, path="/api/auth")
    again = reauth(browser, provider, later)
    assert again.headers["location"].endswith("error=api_access.confirmation_replaced")
    assert poll(program, opened["device_code"]).status_code == 200
    assert len(credentials(ada.id)) == 1


def test_somebody_elses_password_confirms_nothing(app, provider, admin):
    """The person at the provider's page signs in as someone else: nothing of theirs is
    kept and the asker gets no credential."""
    with console(app) as hers, console(app) as his:
        ada = signed_in(hers, provider, admin)
        signed_in(his, provider, admin, BOB)
        asked = ask(hers)
        back = reauth(hers, provider, asked.json()["redirect"], BOB)
        assert back.headers["location"] == f"{PAGE}?view=issued&error=api_access.other_account"
        assert hers.post("/api/auth/api-credentials/collect").status_code == 409
        assert credentials() == [] and ada.id


def test_the_answer_is_refused_when_the_console_session_changed(app, provider, admin):
    """The confirmation belongs to the console session that asked: signed out meanwhile,
    or another account's session on the browser by then, and it confirms nothing."""
    with console(app) as hers:
        signed_in(hers, provider, admin)
        asked = ask(hers)
        assert hers.post("/api/auth/logout").status_code == 200
        back = reauth(hers, provider, asked.json()["redirect"])
        assert back.headers["location"].endswith("error=api_access.session_changed")
        assert credentials() == []


def test_the_answer_is_refused_when_the_browser_is_somebody_elses_session_by_then(
        app, provider, admin):
    """Not "the session is gone" but "it is another account's" —
    the answer comes back to a browser where Bob is signed in now. Ada's password, really
    entered, confirms nothing there, and nothing of it is kept."""
    with console(app) as shared:
        signed_in(shared, provider, admin)
        asked = ask(shared)
        confirm_cookie = shared.cookies.get("launchpad_api_confirm")
        assert shared.post("/api/auth/logout").status_code == 200
        bob = signed_in(shared, provider, admin, BOB)
        shared.cookies.set("launchpad_api_confirm", confirm_cookie, path="/api/auth")
        back = reauth(shared, provider, asked.json()["redirect"])  # Ada's password
        assert back.headers["location"].endswith("error=api_access.session_changed")
        assert credentials() == [] and [row.status for row in pairings()] == ["pending"]
        assert shared.get("/api/auth/status").json()["username"] == bob.username


def test_a_cancelled_or_replayed_answer_confirms_nothing(browser, provider, admin):
    signed_in(browser, provider, admin)
    asked = ask(browser)
    answer = provider.authorize(asked.json()["redirect"], **ADA)
    cancelled = browser.get("/api/auth/oidc/callback",
                            params={"error": "access_denied", "state": answer["state"]})
    assert cancelled.headers["location"].endswith("error=api_access.reauth_cancelled")
    # the confirmation cookie is spent: the real answer, replayed afterwards, is nobody's
    replay = browser.get("/api/auth/oidc/callback", params=answer)
    assert replay.headers["location"] == "/?auth_error=auth.oidc_state_mismatch"
    assert credentials() == []


def test_a_confirmation_does_not_sign_anybody_in_or_touch_the_session(browser, provider, admin):
    ada = signed_in(browser, provider, admin)
    before = browser.cookies.get("launchpad_session")
    console_credential(browser, provider)
    assert browser.cookies.get("launchpad_session") == before
    db = SessionLocal()
    try:
        assert db.get(User, ada.id).login_count == ada.login_count  # no sign-in was recorded
    finally:
        db.close()


def test_the_built_in_administrator_cannot_hold_one(admin):
    listed = admin.get("/api/auth/api-credentials").json()
    assert listed["available"] is False and listed["reason"] == "no_identity"
    assert listed["credentials"] == []
    refused = ask(admin)
    assert refused.status_code == 409 and refused.json()["code"] == "api_access.no_identity"


def test_only_an_environment_the_account_may_work_in(browser, provider, admin):
    signed_in(browser, provider, admin)
    assert ask(browser, workspace_id="nowhere").status_code == 404
    db = SessionLocal()
    try:
        users_service.set_workspace_grants(db, db.query(User).one(), [])
        db.commit()
    finally:
        db.close()
    refused = ask(browser)
    assert refused.status_code == 404 and refused.json()["code"] == "workspace.not_found"


def test_an_account_holds_a_bounded_number(browser, provider, admin, monkeypatch):
    monkeypatch.setattr(get_settings(), "api_access_max_per_user", 2)
    signed_in(browser, provider, admin)
    console_credential(browser, provider, name="one")
    console_credential(browser, provider, name="two")
    refused = ask(browser, "three")
    assert refused.status_code == 409 and refused.json()["code"] == "api_access.too_many"


def test_creator_is_never_client_settable(browser, provider, admin):
    signed_in(browser, provider, admin)
    refused = browser.post("/api/auth/api-credentials",
                           json={"name": "x", "workspace_id": WS, "user_id": "somebody"})
    assert refused.status_code == 422


# ─── listing and deleting ──────────────────────────────────────────────────────


def test_members_see_and_delete_their_own_an_administrator_everyones(app, provider, admin, program):
    with console(app) as hers, console(app) as his:
        signed_in(hers, provider, admin)
        signed_in(his, provider, admin, BOB)
        mine = console_credential(hers, provider)
        other = console_credential(his, provider, BOB, name="bobs")
        assert [c["id"] for c in hers.get("/api/auth/api-credentials").json()["credentials"]] \
            == [mine["id"]]
        # asking for everyone's is an administrator's
        assert [c["id"] for c in hers.get("/api/auth/api-credentials?everyone=true")
                .json()["credentials"]] == [mine["id"]]
        everyone = admin.get("/api/auth/api-credentials?everyone=true").json()["credentials"]
        assert {c["id"]: c["username"] for c in everyone} == {mine["id"]: "ada",
                                                              other["id"]: "bob"}
        # another member's reads as missing
        hidden = hers.delete(f"/api/auth/api-credentials/{other['id']}")
        assert hidden.status_code == 404 and hidden.json()["code"] == "api_access.not_found"
        assert me(program, other["token"]).status_code == 200
        # an administrator ends anybody's; the string is nothing from the next request on
        assert admin.delete(f"/api/auth/api-credentials/{other['id']}").status_code == 200
        assert me(program, other["token"]).status_code == 401
        assert me(program, mine["token"]).status_code == 200


def test_one_click_ends_all_of_ones_own_and_keeps_the_session(app, provider, admin, program):
    with console(app) as hers, console(app) as his:
        ada = signed_in(hers, provider, admin)
        signed_in(his, provider, admin, BOB)
        first = console_credential(hers, provider, name="one")
        second = console_credential(hers, provider, name="two")
        bobs = console_credential(his, provider, BOB)
        gone = hers.delete("/api/auth/api-credentials")
        assert gone.status_code == 200 and gone.json() == {"deleted": 2}
        assert credentials(ada.id) == []
        assert me(program, first["token"]).status_code == 401
        assert me(program, second["token"]).status_code == 401
        assert me(program, bobs["token"]).status_code == 200
        assert hers.get("/api/auth/status").json()["authenticated"] is True


def test_the_list_says_where_and_when_never_what(browser, provider, admin, program):
    signed_in(browser, provider, admin)
    got = console_credential(browser, provider)
    assert me(program, got["token"]).status_code == 200
    (shown,) = browser.get("/api/auth/api-credentials").json()["credentials"]
    assert set(shown) == {"channel", "id", "name", "prefix", "origin", "client_host",
                          "workspace_id", "user_id", "username", "created_at", "last_used_at",
                          "expires_at", "idle_expires_at"}
    assert shown["last_used_at"] is not None
    # the address the request came from is the ledger's, for an operator: behind the load
    # balancer it is the balancer's for everybody, and is shown to nobody
    assert "198.51.100" not in str(shown) and credentials()[0].requested_from


# ─── what ends it ──────────────────────────────────────────────────────────────


def test_seven_days_to_the_second(browser, provider, admin, program, clock):
    ada = signed_in(browser, provider, admin)     # (the account itself is good for 90 days)
    token = console_credential(browser, provider)["token"]
    for day in range(1, 7):          # used every day: never idle
        clock.forward(days=1)
        assert me(program, token).status_code == 200, day
    clock.forward(days=1, seconds=-5)
    assert me(program, token).status_code == 200
    clock.forward(seconds=6)
    assert me(program, token).status_code == 401
    assert credentials(ada.id) == []                     # the row is gone, not disabled
    clock.forward(days=-3)                               # and a clock set back revives nothing
    assert me(program, token).status_code == 401


def test_three_days_without_a_call(browser, provider, admin, program, clock):
    ada = signed_in(browser, provider, admin)
    token = console_credential(browser, provider)["token"]
    clock.forward(days=3, seconds=-5)
    assert me(program, token).status_code == 200         # a use: three more days from here
    clock.forward(days=2)
    assert me(program, token).status_code == 200
    clock.forward(days=3, seconds=5)
    assert me(program, token).status_code == 401
    assert credentials(ada.id) == []


def test_a_credential_never_used_is_idle_from_the_day_it_was_made(browser, provider, admin,
                                                                 program, clock):
    signed_in(browser, provider, admin)
    token = console_credential(browser, provider)["token"]
    clock.forward(days=3, seconds=5)
    assert me(program, token).status_code == 401


def test_both_limits_are_settings(browser, provider, admin, program, clock, monkeypatch):
    monkeypatch.setattr(get_settings(), "api_access_ttl_seconds", 3600)
    monkeypatch.setattr(get_settings(), "api_access_idle_seconds", 600)
    signed_in(browser, provider, admin)
    token = console_credential(browser, provider)["token"]
    clock.forward(seconds=590)
    assert me(program, token).status_code == 200
    clock.forward(seconds=590)
    assert me(program, token).status_code == 200
    clock.forward(seconds=601)
    assert me(program, token).status_code == 401
    defaults = type(get_settings()).model_fields
    assert defaults["api_access_ttl_seconds"].default == 7 * DAY
    assert defaults["api_access_idle_seconds"].default == 3 * DAY


def test_it_never_outlives_the_account(browser, provider, admin, program, clock):
    ada = signed_in(browser, provider, admin)
    tomorrow = (clock.now() + timedelta(days=1)).isoformat()
    assert admin.patch(f"/api/users/{ada.id}", json={"expires_at": tomorrow}).status_code == 200
    db = SessionLocal()
    try:
        account_ends = users_service.as_utc(db.get(User, ada.id).expires_at)
    finally:
        db.close()
    token = console_credential(browser, provider)["token"]
    (row,) = credentials(ada.id)
    assert users_service.as_utc(row.expires_at) == account_ends   # not seven days from now
    clock.forward(seconds=(account_ends - clock.now()).total_seconds() + 5)
    assert me(program, token).status_code == 401


def _sign_out(hers, admin, ada, provider):  # noqa: ARG001 — one signature for every way
    assert hers.post("/api/auth/logout").status_code == 200


def _logout_notification(hers, admin, ada, provider):
    answer = hers.post("/api/auth/oidc/backchannel-logout",
                       data={"logout_token": provider.logout_token(sub=ADA["sub"],
                                                                   sid=ADA["sid"])})
    assert answer.status_code == 200, answer.text


def _disabled(hers, admin, ada, provider):
    assert admin.patch(f"/api/users/{ada.id}", json={"status": "disabled"}).status_code == 200


def _deleted(hers, admin, ada, provider):
    assert admin.delete(f"/api/users/{ada.id}").status_code in (200, 204)


def _withdrawn_by_the_provider(hers, admin, ada, provider):
    db = SessionLocal()
    try:
        assert users_service.disable_for_provider(db, db.get(User, ada.id), "disabled")
    finally:
        db.close()


def _account_expired(hers, admin, ada, provider):
    assert admin.patch(f"/api/users/{ada.id}",
                       json={"expires_at": "2020-01-01T00:00:00Z"}).status_code == 200


def _grant_removed(hers, admin, ada, provider):
    assert admin.patch(f"/api/users/{ada.id}", json={"workspace_ids": []}).status_code == 200


@pytest.mark.parametrize("ended", [_sign_out, _logout_notification, _disabled, _deleted,
                                   _withdrawn_by_the_provider, _account_expired,
                                   _grant_removed])
def test_whatever_ends_the_accounts_sessions_ends_its_credentials_at_once(
        app, provider, admin, program, ended):
    with console(app) as hers, console(app) as his:
        ada = signed_in(hers, provider, admin)
        signed_in(his, provider, admin, BOB)
        token = console_credential(hers, provider)["token"]
        bobs = console_credential(his, provider, BOB)["token"]
        assert me(program, token).status_code == 200
        ended(hers, admin, ada, provider)
        refused = me(program, token)
        assert refused.status_code == 401 and refused.json()["code"] == "auth.invalid_token"
        assert refused.headers["www-authenticate"] == "Bearer"
        assert credentials(ada.id) == []
        assert me(program, bobs).status_code == 200      # nobody else's


def test_a_credential_from_before_the_accounts_sessions_ended_never_works(
        browser, provider, admin, program):
    """The epoch is checked on every use by itself — not only because the rows are
    deleted when sessions end: a row that somehow outlived that (a restore of an older
    ledger, a write that raced the sign-out) is refused and removed where it is used."""
    ada = signed_in(browser, provider, admin)
    token = console_credential(browser, provider)["token"]
    db = SessionLocal()
    try:
        db.get(User, ada.id).session_epoch = (ada.session_epoch or 0) + 1   # nothing else
        db.commit()
    finally:
        db.close()
    assert len(credentials(ada.id)) == 1
    assert me(program, token).status_code == 401
    assert credentials(ada.id) == []


def test_the_account_is_read_on_every_use_whatever_happened_to_its_rows(
        browser, provider, admin, program):
    """Disabling normally ends the sessions and deletes the credentials; a status that
    changed behind that (a restored ledger, a direct write) is still refused on use."""
    ada = signed_in(browser, provider, admin)
    token = console_credential(browser, provider)["token"]
    db = SessionLocal()
    try:
        db.get(User, ada.id).status = users_service.STATUS_DISABLED   # nothing else
        db.commit()
    finally:
        db.close()
    assert len(credentials(ada.id)) == 1
    assert me(program, token).status_code == 401
    assert credentials(ada.id) == []


def test_purging_an_environment_ends_its_credentials_through_the_service(
        browser, provider, admin, program):
    from app.services import api_access as service

    ada = signed_in(browser, provider, admin)
    token = console_credential(browser, provider)["token"]
    (row,) = credentials(ada.id)
    db = SessionLocal()
    try:
        assert service.forget_workspace(db, "elsewhere") == 0
        assert service.forget_workspace(db, row.workspace_id) == 1
        db.commit()
    finally:
        db.close()
    assert me(program, token).status_code == 401
    # its token is not dropped: it waits for the console sign-in of the same session
    from tests.api_access.conftest import owed

    assert owed(held=True) == [kept_token(row)]


def test_a_session_that_merely_lapses_leaves_the_credential(app, provider, admin, program):
    """Closing the browser, or the console session's eight hours running out, is not a
    sign-out: the credential goes on (that is what it is for)."""
    with console(app) as hers:
        ada = signed_in(hers, provider, admin)
        token = console_credential(hers, provider)["token"]
        db = SessionLocal()
        try:
            for row in db.query(users_service.OidcSession).all():
                row.expires_at = users_service.datetime(2020, 1, 1, tzinfo=users_service.UTC)
            db.commit()
            assert users_service.purge_oidc_sessions(db) == 1
            db.commit()
        finally:
            db.close()
        assert me(program, token).status_code == 200
        assert len(credentials(ada.id)) == 1


def test_re_enabling_an_account_brings_no_credential_back(browser, provider, admin, program):
    ada = signed_in(browser, provider, admin)
    token = console_credential(browser, provider)["token"]
    assert admin.patch(f"/api/users/{ada.id}", json={"status": "disabled"}).status_code == 200
    assert admin.patch(f"/api/users/{ada.id}", json={"status": "active"}).status_code == 200
    assert me(program, token).status_code == 401


def test_signing_in_again_does_not_revive_or_replace_anything(browser, provider, admin, program):
    signed_in(browser, provider, admin)
    token = console_credential(browser, provider)["token"]
    assert browser.post("/api/auth/logout").status_code == 200
    assert sso(browser, provider, **ADA).headers["location"] == "/"
    assert me(program, token).status_code == 401
    assert browser.get("/api/auth/api-credentials").json()["credentials"] == []


# ─── what it keeps ─────────────────────────────────────────────────────────────


def test_it_keeps_the_refresh_token_of_its_own_authentication_sealed(browser, provider, admin):
    ada = signed_in(browser, provider, admin)
    before = set(provider.refresh_tokens())
    console_credential(browser, provider)
    (row,) = credentials(ada.id)
    own = kept_token(row)
    assert own in set(provider.refresh_tokens()) - before   # the re-authentication's own
    assert own not in (row.refresh_token or "") and row.idp_session_id == ADA["sid"]
    assert row.session_epoch == ada.session_epoch
    db = SessionLocal()
    try:
        web = db.query(users_service.OidcSession).one()
        assert kept_token(web) != own                       # not the console sign-in's copy
    finally:
        db.close()


def test_a_provider_that_keeps_no_token_still_issues_one(browser, provider, admin, program,
                                                         monkeypatch):
    """`generic`: no token for COA, so nothing is kept — the credential lives by the
    console's own rules (the capability is absent, not compensated)."""
    from app.services import identity_provider

    ada = signed_in(browser, provider, admin)
    monkeypatch.setenv("LAUNCHPAD_OIDC_PROVIDER", "generic")
    get_settings.cache_clear()
    identity_provider.reset()
    try:
        asked = ask(browser)
        # no auth_time from this provider: believed (the capability it lacks)
        back = reauth(browser, provider, asked.json()["redirect"], auth_time=None)
        assert back.headers["location"].endswith("confirmed=1"), back.headers
        token = browser.post("/api/auth/api-credentials/collect").json()["token"]
        (row,) = credentials(ada.id)
        assert row.refresh_token is None
        assert me(program, token).status_code == 200
    finally:
        monkeypatch.delenv("LAUNCHPAD_OIDC_PROVIDER")
        get_settings.cache_clear()
        identity_provider.reset()


def test_issuer_of_the_account_must_be_the_configured_one(browser, provider, admin):
    ada = signed_in(browser, provider, admin)
    db = SessionLocal()
    try:
        db.get(User, ada.id).idp_issuer = ISSUER + "/other"
        db.commit()
    finally:
        db.close()
    asked = ask(browser)
    back = reauth(browser, provider, asked.json()["redirect"])
    assert back.headers["location"].endswith("error=api_access.other_account")


def test_nothing_of_a_credential_reaches_a_log_line(browser, provider, admin, program, caplog):
    caplog.set_level(logging.DEBUG)
    signed_in(browser, provider, admin)
    got = console_credential(browser, provider)
    assert me(program, got["token"]).status_code == 200
    assert browser.delete(f"/api/auth/api-credentials/{got['id']}").status_code == 200
    assert me(program, got["token"]).status_code == 401
    assert got["token"] not in caplog.text and got["token"][5:] not in caplog.text
    for refresh in provider.refresh_tokens():
        assert refresh not in caplog.text
    assert "credential" in caplog.text and api_access.TOKEN_PREFIX not in caplog.text


def test_the_table_has_no_plaintext_column():
    columns = {column.name for column in ApiCredential.__table__.columns}
    assert "token" not in columns and "token_hash" in columns
