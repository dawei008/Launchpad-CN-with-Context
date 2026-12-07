"""An administrator ends somebody's credential: its owner is told.

Without the note the credential would simply vanish from its owner's list, and their
program would fail with nothing on the page to say why. A
credential an ADMINISTRATOR ended leaves a note for its owner — which one, who ended
it, when — on the owner's own list for two weeks. The note holds nothing of the credential
itself, and nobody else reads it. Ending one's own leaves none.
"""

from __future__ import annotations

from datetime import timedelta

from app.core.db import SessionLocal
from app.models.ledger import ApiCredentialNotice
from app.services import api_access
from tests.api_access.conftest import (  # noqa: F401 — fixtures
    admin,
    app,
    browser,
    clock,
    console_credential,
    provider,
)
from tests.coa_delegation.conftest import ADA, signed_in, user_of


def _listing(client) -> dict:
    answer = client.get("/api/auth/api-credentials")
    assert answer.status_code == 200, answer.text
    return answer.json()


def test_the_owner_reads_which_credential_an_administrator_ended_and_who(browser, provider, admin):  # noqa: F811
    signed_in(browser, provider, admin)
    issued = console_credential(browser, provider, name="notebook")
    assert _listing(browser)["ended_by_administrator"] == []

    assert admin.delete(f"/api/auth/api-credentials/{issued['id']}").status_code == 200

    listing = _listing(browser)
    assert listing["credentials"] == []
    (note,) = listing["ended_by_administrator"]
    assert note["name"] == "notebook"
    assert note["prefix"] == issued["prefix"]
    assert note["ended_by"] == "operator"
    assert note["ended_at"]
    # nothing of the credential itself, and nothing a program could use
    assert set(note) == {"id", "name", "prefix", "ended_by", "ended_at"}
    assert issued["token"] not in str(listing)


def test_nobody_else_reads_the_note_not_even_in_everyone_s_list(browser, provider, admin):  # noqa: F811
    signed_in(browser, provider, admin)
    issued = console_credential(browser, provider)
    admin.delete(f"/api/auth/api-credentials/{issued['id']}")
    assert admin.get("/api/auth/api-credentials").json()["ended_by_administrator"] == []
    everyone = admin.get("/api/auth/api-credentials", params={"everyone": "true"}).json()
    assert everyone["ended_by_administrator"] == []


def test_ending_one_s_own_leaves_no_note(browser, provider, admin):  # noqa: F811
    signed_in(browser, provider, admin)
    issued = console_credential(browser, provider)
    assert browser.delete(f"/api/auth/api-credentials/{issued['id']}").status_code == 200
    assert _listing(browser)["ended_by_administrator"] == []
    again = console_credential(browser, provider, name="second")
    assert browser.delete("/api/auth/api-credentials").json()["deleted"] == 1
    assert _listing(browser)["ended_by_administrator"] == []
    assert again["id"]


def test_the_note_goes_after_two_weeks_and_with_the_account(browser, provider, admin, clock):  # noqa: F811
    signed_in(browser, provider, admin)
    issued = console_credential(browser, provider)
    admin.delete(f"/api/auth/api-credentials/{issued['id']}")
    clock.forward(days=13)
    db = SessionLocal()
    try:
        assert len(api_access.notices_of(db, user_of(ADA["sub"]).id)) == 1
        clock.forward(days=2)
        assert api_access.notices_of(db, user_of(ADA["sub"]).id) == []
        db.commit()
        assert db.query(ApiCredentialNotice).count() == 0
    finally:
        db.close()

    # a note that is still there goes with the account it is for
    clock.offset = timedelta(0)
    second = console_credential(browser, provider, name="again")
    admin.delete(f"/api/auth/api-credentials/{second['id']}")
    assert admin.delete(f"/api/users/{user_of(ADA["sub"]).id}").status_code == 200
    db = SessionLocal()
    try:
        assert db.query(ApiCredentialNotice).count() == 0
    finally:
        db.close()
