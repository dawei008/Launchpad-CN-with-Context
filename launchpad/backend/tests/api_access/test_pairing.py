"""Pairing: a program asks, a person confirms in the console and enters the password again,
the program collects — once. And the ways somebody tries to get a credential that is not
theirs (`services/api_access.py`, `routers/api_access.py`)."""

from __future__ import annotations

import hashlib
import logging
import re

import pytest

from app.core.config import get_settings
from app.core.db import SessionLocal
from app.core.errors import AppError
from app.models.ledger import ApiPairing, User
from app.services import api_access
from app.services import users as users_service
from tests.api_access.conftest import (
    BOB,
    PAGE,
    WS,
    approve,
    ask,
    bearer,
    console,
    console_credential,
    credentials,
    me,
    paired,
    pairings,
    poll,
    reauth,
    signed_in,
    start,
)
from tests.oidc_fakes import CONSOLE


def test_the_walk_from_a_program_to_a_credential_of_the_person(browser, provider, admin, program):
    ada = signed_in(browser, provider, admin)
    opened = start(program, client_name="lpapi 1.0", client_host="build-box-3")
    assert set(opened) == {"device_code", "user_code", "verification_uri",
                           "verification_uri_complete", "expires_in", "interval"}
    assert re.fullmatch(r"[BCDFGHJKLMNPQRSTVWXZ]{4}-[BCDFGHJKLMNPQRSTVWXZ]{4}",
                        opened["user_code"])
    assert opened["device_code"].startswith("lpdc_") and len(opened["device_code"]) >= 40
    assert opened["verification_uri"] == f"{CONSOLE}{PAGE}?view=pair"
    assert opened["verification_uri_complete"] == \
        f"{CONSOLE}{PAGE}?view=pair&code={opened['user_code']}"
    assert opened["expires_in"] == 600 and opened["interval"] == 3
    # nobody confirmed: the program waits
    waiting = poll(program, opened["device_code"])
    assert waiting.status_code == 202 and waiting.json() == {"status": "pending", "interval": 3}
    # the person looks the code up: what the program CLAIMS and when it asked — not the
    # address it came from (the load balancer's, for everybody)
    shown = browser.get(f"/api/auth/pairings/{opened['user_code']}").json()
    assert shown["client_name"] == "lpapi 1.0" and shown["client_host"] == "build-box-3"
    assert set(shown) == {"user_code", "client_name", "client_host", "requested_at",
                          "expires_at", "credential_ttl_seconds"}
    assert shown["user_code"] == opened["user_code"] and "198.51.100.7" not in str(shown)
    assert "device_code" not in shown and opened["device_code"] not in str(shown)
    # confirming goes through the password page …
    back = approve(browser, provider, opened["user_code"])
    assert back.headers["location"] == f"{PAGE}?view=pair&confirmed=1"
    assert provider.last_authorization["prompt"] == "login"
    assert provider.last_authorization["max_age"] == "0"
    # … and the next poll is handed the credential of that person
    got = poll(program, opened["device_code"])
    assert got.status_code == 200 and got.headers["cache-control"] == "no-store"
    answer = got.json()
    assert answer["token_type"] == "Bearer" and answer["username"] == "ada"
    assert answer["workspace_id"] == WS and answer["idle_seconds"] == 3 * 86400
    assert 7 * 86400 - 60 <= answer["expires_in"] <= 7 * 86400
    who = me(program, answer["access_token"]).json()
    assert who["username"] == "ada" and who["credential_id"] == answer["credential_id"]
    (row,) = credentials(ada.id)
    assert row.origin == "pairing" and row.name == "lpapi 1.0"
    assert row.client_host == "build-box-3" and row.requested_from == "198.51.100.7"
    assert pairings() == []                       # spent


def test_the_user_code_is_typed_any_way_a_person_types_it(browser, provider, admin, program):
    signed_in(browser, provider, admin)
    code = start(program)["user_code"]
    for typed in (code.lower(), code.replace("-", ""), f" {code[:4]} {code[5:]} "):
        assert browser.get(f"/api/auth/pairings/{typed}").status_code == 200, typed


def test_only_the_device_code_holder_collects_and_only_once(browser, provider, admin, program, app):
    """Bound to whoever started it: the user code (which the person sees, and a shoulder
    surfer may too) collects nothing, another program's device code collects its own, and
    the credential is handed over a single time."""
    signed_in(browser, provider, admin)
    opened = start(program)
    other = start(program)
    approve(browser, provider, opened["user_code"])
    with console(app) as stranger:
        for guess in (opened["user_code"], "lpdc_" + "x" * 43, other["device_code"]):
            answer = poll(stranger, guess)
            assert answer.status_code in (202, 404), answer.text
            assert "access_token" not in answer.text
    first = poll(program, opened["device_code"])
    assert first.status_code == 200
    replay = poll(program, opened["device_code"])
    assert replay.status_code == 404 and replay.json()["code"] == "pairing.not_found"
    assert len(credentials()) == 1
    assert me(program, first.json()["access_token"]).status_code == 200


def test_the_device_code_is_stored_as_a_hash(program):
    opened = start(program)
    (row,) = pairings()
    assert row.device_hash == hashlib.sha256(opened["device_code"].encode()).hexdigest()
    assert opened["device_code"] not in repr(vars(row))


def test_a_pairing_lasts_ten_minutes(browser, provider, admin, program, clock):
    signed_in(browser, provider, admin)
    opened = start(program)
    clock.forward(seconds=601)
    gone = browser.get(f"/api/auth/pairings/{opened['user_code']}")
    assert gone.status_code == 404 and gone.json()["code"] == "pairing.not_found"
    expired = poll(program, opened["device_code"])
    assert expired.status_code == 410 and expired.json()["code"] == "pairing.expired"
    assert pairings() == []


def test_a_confirmation_that_arrives_after_the_pairing_expired_confirms_nothing(
        browser, provider, admin, program, clock):
    signed_in(browser, provider, admin)
    opened = start(program)
    asked = browser.post(f"/api/auth/pairings/{opened['user_code']}/approve",
                         json={"workspace_id": WS})
    clock.forward(seconds=601)           # the person dawdled at the password page
    back = reauth(browser, provider, asked.json()["redirect"])
    assert back.headers["location"] == f"{PAGE}?view=pair&error=pairing.expired"
    assert credentials() == []


def test_declining_tells_the_program(browser, provider, admin, program):
    signed_in(browser, provider, admin)
    opened = start(program)
    assert browser.post(f"/api/auth/pairings/{opened['user_code']}/deny").json() == {
        "denied": True}
    declined = poll(program, opened["device_code"])
    assert declined.status_code == 410 and declined.json()["code"] == "pairing.denied"
    assert pairings() == [] and credentials() == []


def test_polling_faster_than_the_interval_is_told_to_slow_down(program, clock):
    opened = start(program)
    assert poll(program, opened["device_code"]).status_code == 202
    hasty = poll(program, opened["device_code"])
    assert hasty.status_code == 429 and hasty.json()["code"] == "pairing.slow_down"
    assert hasty.headers["retry-after"] == "3"
    clock.forward(seconds=7)
    assert poll(program, opened["device_code"]).status_code == 202


# ─── somebody who is not the person ────────────────────────────────────────────


def test_nobody_without_a_session_sees_or_confirms_a_code(app, program):
    opened = start(program)
    with console(app) as anonymous:
        for call in (lambda: anonymous.get(f"/api/auth/pairings/{opened['user_code']}"),
                     lambda: anonymous.post(f"/api/auth/pairings/{opened['user_code']}/approve",
                                            json={"workspace_id": WS}),
                     lambda: anonymous.post(f"/api/auth/pairings/{opened['user_code']}/deny"),
                     lambda: ask(anonymous),
                     lambda: anonymous.post("/api/auth/api-credentials/collect"),
                     lambda: anonymous.get("/api/auth/api-credentials"),
                     lambda: anonymous.delete("/api/auth/api-credentials")):
            answer = call()
            assert answer.status_code == 401 and answer.json()["code"] == "auth.required"
    assert poll(program, opened["device_code"]).status_code == 202


def test_a_link_cannot_start_a_confirmation(browser, provider, admin, program):
    """What a phishing page can make a browser do is a GET: no route starts a confirmation
    on one, so nobody lands on the provider's password page for a pairing whose details
    they were not shown."""
    signed_in(browser, provider, admin)
    opened = start(program)
    for path in (f"/api/auth/pairings/{opened['user_code']}/approve",
                 "/api/auth/api-credentials/collect"):
        assert browser.get(path).status_code == 405
    assert poll(program, opened["device_code"]).status_code == 202


def test_guessing_user_codes_is_capped_per_account(browser, provider, admin, program):
    signed_in(browser, provider, admin)
    real = start(program)["user_code"]
    wrong = [browser.get(f"/api/auth/pairings/BCDF-GHJ{letter}") for letter in "BCDFGHJKLM"]
    assert {answer.status_code for answer in wrong} == {404}
    limited = browser.get(f"/api/auth/pairings/{real}")      # even the right one, now
    assert limited.status_code == 429 and limited.json()["code"] == "auth.rate_limited"
    assert int(limited.headers["retry-after"]) >= 1
    refused = browser.post(f"/api/auth/pairings/{real}/approve", json={"workspace_id": WS})
    assert refused.status_code == 429
    assert api_access.USER_CODE_MISS_LIMIT == 10
    assert len(api_access.USER_CODE_ALPHABET) ** api_access.USER_CODE_LENGTH > 2 ** 34


def test_one_accounts_wrong_guesses_do_not_lock_another_out(app, provider, admin, program):
    with console(app) as hers, console(app) as his:
        signed_in(hers, provider, admin)
        signed_in(his, provider, admin, BOB)
        real = start(program)["user_code"]
        for letter in "BCDFGHJKLM":
            hers.get(f"/api/auth/pairings/BCDF-GHJ{letter}")
        assert hers.get(f"/api/auth/pairings/{real}").status_code == 429
        assert his.get(f"/api/auth/pairings/{real}").status_code == 200


def test_guessing_device_codes_is_a_404_every_time_and_goes_in_the_journal(
        app, program, monkeypatch, caplog):
    """A device code is 256 random bits: there is nothing to slow down. A source that
    sends made-up ones is noted once (a WARNING) and never answered 429 — behind the load
    balancer that source is everybody, and a waiting program must go on being answered."""
    monkeypatch.setattr(get_settings(), "auth_api_credential_ip_limit", 3)
    caplog.set_level(logging.WARNING, logger="launchpad.auth")
    opened = start(program)
    codes = [poll(program, f"lpdc_guess{i}").status_code for i in range(8)]
    assert codes == [404] * 8
    assert caplog.text.count("/v1 credential rate limit") == 1
    assert poll(program, opened["device_code"]).status_code == 202  # still being answered


def test_opening_pairings_is_never_refused_per_source_the_oldest_unseen_makes_room(
        browser, provider, admin, program, monkeypatch, caplog):
    """Nothing is counted per source: behind the load balancer one source is everybody's
    programs, and a limit on it would lock them all out. A full table drops the oldest
    pairing nobody has looked at."""
    signed_in(browser, provider, admin)
    monkeypatch.setattr(api_access, "MAX_OPEN_PAIRINGS", 4)
    caplog.set_level(logging.WARNING, logger="launchpad.api_access")
    looked_at = start(program, client_name="hers")
    assert browser.get(f"/api/auth/pairings/{looked_at['user_code']}").status_code == 200
    flood = [start(program) for _ in range(40)]  # one source, ten times what the table holds
    assert [row.client_name == "hers" for row in pairings()].count(True) == 1
    assert len(pairings()) == 4 and "making room" in caplog.text
    # the newest three wait; the flood's older ones made room one by one
    assert [poll(program, one["device_code"]).status_code for one in flood[-3:]] == [202] * 3
    assert poll(program, flood[0]["device_code"]).status_code == 404
    # the one a person is looking at is still there, and can be confirmed
    assert approve(browser, provider, looked_at["user_code"]).headers["location"].endswith(
        "confirmed=1")
    # a table of pairings people ARE looking at: the oldest of those goes
    for one in flood[-3:]:
        assert browser.get(f"/api/auth/pairings/{one['user_code']}").status_code == 200
    newest = start(program)
    assert poll(program, flood[-3]["device_code"]).status_code == 404
    assert poll(program, newest["device_code"]).status_code == 202
    # a confirmed pairing (a password was entered for it) is never the one to go
    assert poll(program, looked_at["device_code"]).status_code == 200


def test_a_table_of_confirmed_pairings_is_the_only_thing_that_refuses(
        browser, provider, admin, program, monkeypatch):
    signed_in(browser, provider, admin)
    monkeypatch.setattr(api_access, "MAX_OPEN_PAIRINGS", 2)
    for _ in range(2):
        opened = start(program)
        assert approve(browser, provider, opened["user_code"]).headers["location"].endswith(
            "confirmed=1")
    busy = program.post("/v1/auth/pairings", json={})
    assert busy.status_code == 429 and busy.json()["code"] == "pairing.busy"


def test_what_a_program_says_about_itself_is_cleaned_and_bounded(browser, provider, admin, program):
    signed_in(browser, provider, admin)
    opened = start(program, client_name="<script>alert(1)</script>\n  IT   helpdesk  ",
                   client_host="host‮name")
    shown = browser.get(f"/api/auth/pairings/{opened['user_code']}").json()
    assert shown["client_name"] == "scriptalert(1)/script IT helpdesk"
    assert shown["client_host"] == "hostname"
    too_long = program.post("/v1/auth/pairings", json={"client_name": "x" * 65})
    assert too_long.status_code == 422
    unknown = program.post("/v1/auth/pairings", json={"user": "ada"})
    assert unknown.status_code == 422


def test_whoever_confirms_is_whom_the_credential_stands_for(app, provider, admin, program):
    """Bob confirms a code that Ada's program showed: the program gets BOB's credential,
    never Ada's — and it says so, which is how Ada's program (and Ada) can tell."""
    with console(app) as hers, console(app) as his:
        signed_in(hers, provider, admin)
        bob = signed_in(his, provider, admin, BOB)
        got = paired(program, his, provider, BOB)
        assert got["username"] == "bob"
        assert me(program, got["access_token"]).json()["username"] == "bob"
        assert [row.user_id for row in credentials()] == [bob.id]


def test_signing_out_between_the_confirmation_and_the_collection_hands_nothing_over(
        browser, provider, admin, program):
    signed_in(browser, provider, admin)
    opened = start(program)
    approve(browser, provider, opened["user_code"])
    assert browser.post("/api/auth/logout").status_code == 200
    answer = poll(program, opened["device_code"])
    assert answer.status_code == 404 and "access_token" not in answer.text
    assert credentials() == [] and pairings() == []


def test_a_confirmation_from_before_the_accounts_sessions_ended_hands_nothing_over(
        browser, provider, admin, program):
    """Checked at the handover itself, whatever happened to the row meanwhile."""
    ada = signed_in(browser, provider, admin)
    opened = start(program)
    approve(browser, provider, opened["user_code"])
    db = SessionLocal()
    try:
        db.query(type(ada)).filter_by(id=ada.id).update(
            {"session_epoch": (ada.session_epoch or 0) + 1})
        db.commit()
    finally:
        db.close()
    assert len(pairings()) == 1
    answer = poll(program, opened["device_code"])
    assert answer.status_code == 410 and answer.json()["code"] == "pairing.denied"
    assert credentials() == [] and pairings() == []


def test_the_environment_is_checked_again_when_the_answer_comes_back(browser, provider, admin,
                                                                     program):
    """The grant was withdrawn while the person was at the password page."""
    ada = signed_in(browser, provider, admin)
    opened = start(program)
    asked = browser.post(f"/api/auth/pairings/{opened['user_code']}/approve",
                         json={"workspace_id": WS})
    assert admin.patch(f"/api/users/{ada.id}", json={"workspace_ids": []}).status_code == 200
    back = reauth(browser, provider, asked.json()["redirect"])
    assert back.headers["location"] == f"{PAGE}?view=pair&error=workspace.not_found"
    assert poll(program, opened["device_code"]).status_code == 202


def test_a_disabled_account_s_confirmation_hands_nothing_over(browser, provider, admin, program):
    ada = signed_in(browser, provider, admin)
    opened = start(program)
    approve(browser, provider, opened["user_code"])
    db = SessionLocal()
    try:   # the row survives a status flip made behind the service's back …
        row = db.query(ApiPairing).one()
        assert row.status == "approved" and row.user_id == ada.id
        db.query(type(ada)).filter_by(id=ada.id).update({"status": "disabled"})
        db.commit()
    finally:
        db.close()
    answer = poll(program, opened["device_code"])   # … and the handover re-reads the account
    assert answer.status_code == 410 and answer.json()["code"] == "pairing.denied"
    assert credentials() == [] and pairings() == []


def test_a_confirmed_pairing_cannot_be_confirmed_again_by_somebody_else(app, provider, admin,
                                                                        program):
    with console(app) as hers, console(app) as his:
        signed_in(hers, provider, admin)
        signed_in(his, provider, admin, BOB)
        opened = start(program)
        asked_by_bob = his.post(f"/api/auth/pairings/{opened['user_code']}/approve",
                                json={"workspace_id": WS})
        assert approve(hers, provider, opened["user_code"]).headers["location"].endswith(
            "confirmed=1")
        late = reauth(his, provider, asked_by_bob.json()["redirect"], BOB)
        # her request replaced his as the one confirmation the pairing was waiting for
        assert late.headers["location"].endswith("error=api_access.confirmation_replaced")
        assert his.get(f"/api/auth/pairings/{opened['user_code']}").status_code == 404
        got = poll(program, opened["device_code"]).json()
        assert got["username"] == "ada"


def test_confirming_is_one_conditional_step_a_pairing_no_longer_waiting_is_not_confirmed(
        browser, provider, admin, program, clock):
    """`approve_pairing` itself — the statement that confirms only
    a pairing that still waits and has not run out, whatever was checked before it. Two
    people confirming one code, or a confirmation that arrives after the ten minutes."""
    ada = signed_in(browser, provider, admin)
    kept = api_access.Kept(refresh_token=None, idp_session_id=None)

    def confirm(row) -> str | None:
        db = SessionLocal()
        try:
            api_access.approve_pairing(db, row, user=db.get(User, ada.id), workspace_id=WS,
                                       kept=kept)
            return None
        except AppError as refused:
            return refused.code
        finally:
            db.close()

    opened = start(program)
    (row,) = pairings()  # read while it waits: what a second confirmer would hold
    assert confirm(row) is None
    assert confirm(row) == "pairing.not_found"  # already confirmed: not a second time
    assert poll(program, opened["device_code"]).status_code == 200
    late = start(program)
    (row,) = pairings()
    clock.forward(minutes=11)
    assert confirm(row) == "pairing.not_found"  # ran out while the person was away
    assert [one.status for one in pairings()] == ["pending"]
    assert poll(program, late["device_code"]).status_code == 410


def test_a_programs_poll_never_collects_what_a_console_page_asked_for(browser, provider, admin,
                                                                      program):
    """The console's own request rides in an HttpOnly cookie; even somebody who learned
    that device code cannot collect it over `/v1`, and its user code is not confirmable
    on the pairing page."""
    signed_in(browser, provider, admin)
    asked = ask(browser)
    device_code = browser.cookies.get("launchpad_api_collect")
    assert device_code and device_code.startswith("lpdc_")
    reauth(browser, provider, asked.json()["redirect"])
    stolen = poll(program, device_code)
    assert stolen.status_code == 404 and "access_token" not in stolen.text
    (row,) = pairings()
    hidden = browser.get(f"/api/auth/pairings/{row.user_code}")
    assert hidden.status_code == 404
    assert browser.post("/api/auth/api-credentials/collect").status_code == 201


def test_a_console_request_is_not_confirmable_on_the_pairing_page_while_it_waits(
        browser, provider, admin):
    """Its user code exists (every request has one) but only the page's own confirmation
    — which carries the request in a cookie — can confirm it."""
    signed_in(browser, provider, admin)
    assert ask(browser).status_code == 200
    (row,) = pairings()
    assert row.origin == "console" and row.status == "pending"
    assert browser.get(f"/api/auth/pairings/{row.user_code}").status_code == 404
    refused = browser.post(f"/api/auth/pairings/{row.user_code}/approve", json={"workspace_id": WS})
    assert refused.status_code == 404


def test_two_polls_at_once_get_one_credential(browser, provider, admin, program, monkeypatch):
    """The handover is one conditional delete: a poll that loaded the confirmed pairing
    and then lost the race gets nothing."""
    signed_in(browser, provider, admin)
    opened = start(program)
    approve(browser, provider, opened["user_code"])
    real_lock = users_service.account_mutation_lock
    won: list[int] = []

    class Racing:
        """The lock of the first poll: before it is entered, another poll goes through."""

        def __enter__(self):
            if not won:
                won.append(1)
                monkeypatch.setattr(users_service, "account_mutation_lock", real_lock)
                assert poll(program, opened["device_code"]).status_code == 200
            return real_lock().__enter__()

        def __exit__(self, *exc):
            return real_lock().__exit__(*exc)

    monkeypatch.setattr(users_service, "account_mutation_lock", Racing)
    db = SessionLocal()
    try:
        with pytest.raises(api_access.Invalid):
            api_access.collect(db, opened["device_code"])
    finally:
        db.close()
    assert len(credentials()) == 1 and pairings() == []


def test_another_account_cannot_collect_what_one_confirmed_in_the_console(app, provider, admin):
    """Even holding the device code of somebody's console request (it never leaves an
    HttpOnly cookie), another signed-in account collects nothing with it."""
    with console(app) as hers, console(app) as his:
        ada = signed_in(hers, provider, admin)
        bob = signed_in(his, provider, admin, BOB)
        asked = ask(hers)
        reauth(hers, provider, asked.json()["redirect"])
        device_code = hers.cookies.get("launchpad_api_collect")
        db = SessionLocal()
        try:
            with pytest.raises(api_access.Invalid):
                api_access.collect(db, device_code, expected_user_id=bob.id)
            assert len(pairings()) == 1 and credentials() == []   # not spent by the attempt
            credential, raw, owner = api_access.collect(db, device_code,
                                                        expected_user_id=ada.id)
            assert owner.id == ada.id and credential.user_id == ada.id and raw
        finally:
            db.close()


def test_the_cookies_of_a_confirmation_are_scoped_and_unreadable(browser, provider, admin):
    signed_in(browser, provider, admin)
    asked = ask(browser)
    set_cookies = asked.headers.get_list("set-cookie")
    assert len(set_cookies) == 2
    for header in set_cookies:
        lowered = header.lower()
        assert "httponly" in lowered and "secure" in lowered and "samesite=lax" in lowered
        assert "path=/api/auth" in lowered and "max-age=600" in lowered
    confirm = next(h for h in set_cookies if h.startswith("launchpad_api_confirm="))
    # encrypted: the state, the verifier and the pairing are not readable in it
    assert "lpdc_" not in confirm and WS not in confirm.split(";")[0]


def test_a_credential_cannot_ask_for_another_one(browser, provider, admin, program):
    """A credential works on `/v1` and nowhere else: it is not a console session."""
    signed_in(browser, provider, admin)
    token = console_credential(browser, provider)["token"]
    for call in (lambda: program.get("/api/auth/api-credentials", headers=bearer(token)),
                 lambda: program.post("/api/auth/api-credentials", headers=bearer(token),
                                      json={"name": "more", "workspace_id": WS}),
                 lambda: program.get("/api/agents", headers=bearer(token)),
                 lambda: program.get("/api/auth/status", headers=bearer(token))):
        answer = call()
        assert answer.status_code == 401 or answer.json().get("authenticated") is False
