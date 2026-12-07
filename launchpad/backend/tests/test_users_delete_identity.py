"""Deleting an account in Users deletes it on both sides, or not at all.

Removing the console's row and nothing else would leave the account at the identity
provider, its password and its groups: the person would sign in again and be back as a
pending account. So the
console asks the provider's applications function to delete the account it once approved
(`delete-approved-account`, `coa/idp/init/applications.py`) and removes its own row only
when the provider's account is gone. A refusal or an outage leaves both sides as they were.

The function here is a stand-in with the real one's contract: it deletes an account an
approval let in, answers `found: false` for one it does not hold, and refuses any other
with a `ValueError`. The real one against a real provider: `tests/e2e/oidc-local/applications.py`.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.core.db import SessionLocal
from app.models.ledger import User
from app.services import identity_provider
from tests import accounts
from tests import test_account_applications as applications_suite
from tests.oidc_fakes import ISSUER
from tests.test_account_applications import ADMIN, LI, ZHANG, Applications, _client, _reconfigured

# the same deployment as the applications suite: its fixtures, with this file's `function`
provider = applications_suite.provider
app = applications_suite.app
admin = applications_suite.admin

OPERATOR_OPENED = "5f0c0f6e-1111-4222-8333-00000000000a"


class Provider(Applications):
    """The applications function with the fifth action: the reverse of an approval."""

    def __init__(self) -> None:
        super().__init__()
        # accounts an operator opened: id → login name. Not the console's to delete.
        self.operator_opened: dict[str, str] = {}
        # answer like an identity function that does not know the delete action
        self.outdated = False
        # what the provider's directory says of an address: {"id", "username", "enabled"}
        self.directory: dict[str, dict[str, Any]] = {}
        # the data service's side of a delete: what the answer says of the grants it
        # took back ({} = a function with no data service to ask), and the data domains the
        # person alone owns - while there are any, nothing is deleted
        self.grants: dict[str, Any] = {}
        self.sole_owner_of: list[str] = []

    def _act(self, event: dict[str, Any]) -> dict[str, Any]:
        if event["action"] == "get-user":
            # the read-only function (`get-user` by e-mail): the same stand-in answers both
            held = self.directory.get(event["email"])
            return {"email": event["email"], "exists": held is not None, **(held or {})}
        if event["action"] != "delete-approved-account":
            return super()._act(event)
        if self.outdated:
            raise ValueError(
                "this function answers list-, approve-, reject- and sweep-applications only; "
                "every other action is the administration function's"
            )
        assert set(event) <= {"action", "id", "username", "by", "grants"}
        assert event["grants"] == "revoke"  # what the console says: see test_account_data_grants.py
        if self.sole_owner_of:
            return {"id": event["id"], "username": event["username"], "found": True,
                    "deleted": False, "soleOwnerOf": list(self.sole_owner_of)}
        if event["id"] in self.operator_opened:
            if self.operator_opened[event["id"]] != event["username"]:
                raise ValueError("the id and the login name do not belong to the same account")
            raise ValueError(
                "this account is not deleted here: it did not come in through the application "
                "page (it carries no contact address): an operator opened it. Only the "
                "administration function deletes it"
            )
        held = self.approved.get(event["id"])
        if held is None:
            return {"id": event["id"], "username": event["username"], "found": False,
                    "deleted": False, **self.grants}
        if held["username"] != event["username"]:
            raise ValueError("the id and the login name do not belong to the same account")
        del self.approved[event["id"]]
        return {"id": event["id"], "username": held["username"], "found": True,
                "deleted": True, "by": event.get("by"), **self.grants}


@pytest.fixture
def function(monkeypatch) -> Provider:
    fake = Provider()
    monkeypatch.setattr(identity_provider, "_lambda_client", lambda: fake)
    return fake


def _row(user_id: str) -> User | None:
    db = SessionLocal()
    try:
        row = db.get(User, user_id)
        if row is not None:
            db.expunge(row)
        return row
    finally:
        db.close()


def _approved(admin, function, sub: str = ZHANG, username: str = "zhangsan") -> str:
    """An application approved through the console; returns the console account's id."""
    function.apply(sub, username)
    answer = admin.post(f"/api/users/applications/{sub}/approve", json={})
    assert answer.status_code == 200, answer.text
    function.asked.clear()
    return answer.json()["id"]


def _console_account_of(sub: str, username: str, email: str, *, issuer: str = ISSUER) -> str:
    """An approved console account of an identity at the configured provider that did not
    come in through an application (an operator opened it there)."""
    db = SessionLocal()
    try:
        user = User(username=username, username_key=username.lower(), email=email,
                    idp_issuer=issuer, idp_subject=sub, role="member", status="active")
        db.add(user)
        db.commit()
        return user.id
    finally:
        db.close()


# ─── both sides ─────────────────────────────────────────────────────────────────


def test_deleting_an_approved_account_deletes_it_at_the_provider_first(admin, function):
    user_id = _approved(admin, function)

    answer = admin.delete(f"/api/users/{user_id}")

    assert answer.status_code == 200, answer.text
    assert answer.json() == {"ok": True, "identity": "deleted"}
    # the provider was asked for exactly this account, by both of its names, and by whom
    assert function.asked == [{
        "action": "delete-approved-account", "id": ZHANG, "username": "zhangsan",
        "by": ADMIN["username"], "grants": "revoke",
    }]
    assert ZHANG not in function.approved
    assert _row(user_id) is None
    assert admin.get("/api/users", params={"q": "zhangsan"}).json()["total"] == 0


def test_the_login_name_is_the_provider_s_even_when_the_console_s_differs(admin, function):
    # an earlier console account already holds the name: the new one is named apart
    accounts.first_sign_in("zhangsan", "someone.else@acme-corp.com")
    user_id = _approved(admin, function)
    row = _row(user_id)
    assert row is not None and row.username != "zhangsan"

    assert admin.delete(f"/api/users/{user_id}").json()["identity"] == "deleted"
    assert function.asked[0]["username"] == "zhangsan"


def test_an_account_already_gone_at_the_provider_is_removed_here(admin, function):
    user_id = _approved(admin, function)
    del function.approved[ZHANG]  # an operator deleted it there

    answer = admin.delete(f"/api/users/{user_id}")

    assert answer.status_code == 200
    assert answer.json() == {"ok": True, "identity": "absent"}
    assert _row(user_id) is None


# ─── or neither ─────────────────────────────────────────────────────────────────


def test_an_account_the_provider_keeps_is_not_deleted_here_either(admin, function, app):
    function.operator_opened[OPERATOR_OPENED] = "analyst"
    user_id = _console_account_of(OPERATOR_OPENED, "analyst", "analyst@corp.example")

    answer = admin.delete(f"/api/users/{user_id}")

    assert answer.status_code == 409, answer.text
    body = answer.json()
    assert body["code"] == "users.identity_kept"
    assert "an operator opened it" in body["detail"]["reason"]
    assert body["detail"]["user_id"] == user_id
    kept = _row(user_id)
    assert kept is not None and kept.status == "active"
    # the administrator's other tools still work on it
    assert admin.patch(f"/api/users/{user_id}", json={"status": "disabled"}).status_code == 200


def test_the_refusal_names_the_account_as_the_provider_knows_it(admin, function, monkeypatch):
    """The console keeps no login name. Where the provider's directory can be asked, the
    account is named as the provider knows it, so that the refusal is about the account
    and not about two names that do not belong together (an
    operator-opened account whose login name is its e-mail address)."""
    function.operator_opened[OPERATOR_OPENED] = "analyst@corp.example"
    function.directory["analyst@corp.example"] = {
        "id": OPERATOR_OPENED, "username": "analyst@corp.example", "enabled": True,
    }
    user_id = _console_account_of(OPERATOR_OPENED, "analyst", "analyst@corp.example")
    with _reconfigured(
        monkeypatch, LAUNCHPAD_OIDC_DIRECTORY_FUNCTION="coa3-v3-idp-directory"
    ) as client:
        assert client.post("/api/auth/login", json=ADMIN).status_code == 200
        answer = client.delete(f"/api/users/{user_id}")
    assert answer.status_code == 409 and answer.json()["code"] == "users.identity_kept"
    assert "an operator opened it" in answer.json()["detail"]["reason"]
    asked = [event for event in function.asked if event["action"] == "delete-approved-account"]
    assert [event["username"] for event in asked] == ["analyst@corp.example"]
    assert _row(user_id) is not None


def test_the_directory_s_word_about_another_account_is_not_taken(admin, function, monkeypatch):
    # the address is held by ANOTHER account there now: its login name is not this one's
    user_id = _approved(admin, function)
    function.directory["zhangsan@platform.invalid"] = {
        "id": "another-account", "username": "somebody-else", "enabled": True,
    }
    with _reconfigured(
        monkeypatch, LAUNCHPAD_OIDC_DIRECTORY_FUNCTION="coa3-v3-idp-directory"
    ) as client:
        assert client.post("/api/auth/login", json=ADMIN).status_code == 200
        assert client.delete(f"/api/users/{user_id}").json()["identity"] == "deleted"
    asked = [event for event in function.asked if event["action"] == "delete-approved-account"]
    assert [(event["id"], event["username"]) for event in asked] == [(ZHANG, "zhangsan")]


def test_an_outage_of_the_provider_s_function_keeps_both_accounts(admin, function):
    """What the console can say of a function that did not answer is that it did not finish
    (it takes the person's grants back before it deletes — `test_account_data_grants.py`)."""
    user_id = _approved(admin, function)
    function.fail = TimeoutError("read timed out")

    answer = admin.delete(f"/api/users/{user_id}")

    assert answer.status_code == 503
    assert answer.json()["code"] == "users.delete_unfinished"
    assert _row(user_id) is not None and ZHANG in function.approved
    # and the same request goes through once the function answers again
    function.fail = None
    assert admin.delete(f"/api/users/{user_id}").json()["identity"] == "deleted"


def test_a_function_older_than_the_action_says_what_to_upgrade(admin, function):
    user_id = _approved(admin, function)
    function.outdated = True

    answer = admin.delete(f"/api/users/{user_id}")

    assert answer.status_code == 409
    assert answer.json()["code"] == "users.identity_function_outdated"
    assert _row(user_id) is not None and ZHANG in function.approved


def test_what_the_console_itself_refuses_is_refused_before_the_provider_is_asked(
    admin, function, app
):
    user_id = _approved(admin, function)
    with _client(app) as client:
        accounts.set_session(client, _identity_of(user_id, admin))
        answer = client.delete(f"/api/users/{user_id}")
    assert answer.status_code == 409 and answer.json()["code"] == "users.self_delete"
    assert function.asked == [] and ZHANG in function.approved
    assert _row(user_id) is not None


def _identity_of(user_id: str, admin):
    """The session of `user_id` as an administrator of the console."""
    from app.routers import auth

    assert admin.patch(f"/api/users/{user_id}", json={"role": "admin"}).status_code == 200
    row = _row(user_id)
    assert row is not None
    return auth.Identity(
        username=row.username, role="admin", email=row.email, user_id=row.id,
        permissions=auth.granted_permissions(row.permissions),
        session_epoch=row.session_epoch or 0,
    )


def test_the_last_administrator_row_is_refused_before_the_provider_is_asked(admin, function):
    user_id = _approved(admin, function)
    assert admin.patch(f"/api/users/{user_id}", json={"role": "admin"}).status_code == 200

    answer = admin.delete(f"/api/users/{user_id}")

    assert answer.status_code == 409 and answer.json()["code"] == "users.last_admin"
    assert function.asked == [] and ZHANG in function.approved


# ─── where the provider's accounts are not the console's to delete ──────────────


def test_without_an_applications_function_only_the_console_account_goes_and_the_answer_says_so(
    admin, function, monkeypatch
):
    user_id = _approved(admin, function, LI, "lisi")
    with _reconfigured(monkeypatch, LAUNCHPAD_OIDC_APPLICATIONS_FUNCTION="") as client:
        assert client.post("/api/auth/login", json=ADMIN).status_code == 200
        assert client.get("/api/users/stats").json()["deletes_identity"] is False
        answer = client.delete(f"/api/users/{user_id}")
    assert answer.status_code == 200
    assert answer.json() == {"ok": True, "identity": "unmanaged"}
    assert function.asked == [] and LI in function.approved
    assert _row(user_id) is None


def test_the_users_page_is_told_whether_deleting_reaches_the_provider(admin):
    assert admin.get("/api/users/stats").json()["deletes_identity"] is True


def test_an_account_of_another_provider_is_only_the_console_s(admin, function, app):
    # a row left from a provider this console no longer signs people in at
    user_id = _console_account_of(ZHANG, "stale", "stale@corp.example",
                                  issuer="https://former.example/realms/old")
    function.approved[ZHANG] = {"id": ZHANG, "username": "stale"}  # another account, same id

    answer = admin.delete(f"/api/users/{user_id}")

    assert answer.json() == {"ok": True, "identity": "unmanaged"}
    assert function.asked == [] and ZHANG in function.approved
