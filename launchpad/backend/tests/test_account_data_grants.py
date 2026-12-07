"""An account's grants in the data service end with the account, and a login name is
approved again without any.

The data service grants by the address a token carries, and the address follows the login
name. Were the grants left behind when an administrator deletes an account, somebody else who
applies under the same login name and is approved with nothing ticked would hold the first
person's data role from the first sign-in.

Taking the grants back is the provider's function's (`coa/idp/init/grants.py`: it asks the
data service before it deletes an account and before it gives an address to an applicant;
`coa/idp/tests/test_account_grants.py` and the data service's own
`test_account_grants.py` hold that). The console's part, held here:

* it says `"grants": "revoke"` on both actions, so that an identity function older than the
  console — which would delete or approve and leave the grants — refuses, nothing changed;
* it tells the administrator what became of the grants (`data_grants_revoked`);
* the only owner of a data domain is not deleted: the answer names the domains;
* it reads and writes no grant itself, with anybody's token.

The function here is the stand-in of `test_users_delete_identity.py`.
"""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from app.services import idp_applications
from tests import test_users_delete_identity as delete_suite
from tests.test_account_applications import ADMIN, ZHANG
from tests.test_users_delete_identity import _approved, _row

provider = delete_suite.provider
app = delete_suite.app
admin = delete_suite.admin
function = delete_suite.function


# ─── deleting ───────────────────────────────────────────────────────────────────


def test_the_answer_says_how_many_grants_went_with_the_account(admin, function):
    user_id = _approved(admin, function)
    function.grants = {"grantsRevoked": 3}

    answer = admin.delete(f"/api/users/{user_id}")

    assert answer.status_code == 200, answer.text
    assert answer.json() == {"ok": True, "identity": "deleted", "data_grants_revoked": 3}
    assert function.asked[-1]["grants"] == "revoke"
    assert _row(user_id) is None


def test_an_account_gone_at_the_provider_still_has_what_was_left_taken_back(admin, function):
    user_id = _approved(admin, function)
    del function.approved[ZHANG]
    function.grants = {"grantsRevoked": 1}

    answer = admin.delete(f"/api/users/{user_id}")

    assert answer.json() == {"ok": True, "identity": "absent", "data_grants_revoked": 1}
    assert _row(user_id) is None


def test_the_only_owner_of_a_data_domain_is_not_deleted_and_the_domains_are_named(admin, function):
    user_id = _approved(admin, function)
    function.sole_owner_of = ["7f1c2b5e-finance", "9a0d-sales"]

    answer = admin.delete(f"/api/users/{user_id}")

    assert answer.status_code == 409, answer.text
    body = answer.json()
    assert body["code"] == "users.sole_data_owner"
    assert body["detail"] == {
        "user_id": user_id, "namespaces": ["7f1c2b5e-finance", "9a0d-sales"], "total": 2,
    }
    # nothing changed on either side, and the account is still usable
    assert ZHANG in function.approved
    kept = _row(user_id)
    assert kept is not None and kept.status == "active"

    # once the domains have another owner the same request deletes it
    function.sole_owner_of = []
    assert admin.delete(f"/api/users/{user_id}").json()["identity"] == "deleted"


def _locale(code: str) -> dict[str, str]:
    """What the page shows for an error code, in both languages."""
    locales = Path(__file__).resolve().parents[2] / "frontend" / "src" / "locales"
    shown = {}
    for name in ("en", "zh-CN"):
        catalogue = json.loads((locales / name / "common.json").read_text(encoding="utf-8"))
        shown[name] = catalogue["apiErrors"][code]
    return shown


@pytest.mark.parametrize(
    "how", ["grants not all taken back", "provider did not delete", "no answer"]
)
def test_a_function_that_did_not_finish_is_not_reported_as_nothing_changed(admin, function, how):
    """The function takes the grants back first, so when it
    then fails — some grants could not be removed, the provider did not delete the account
    after they went, or its answer never arrived — the person still has the account and has
    lost some or all data access. The console must not say "nothing was deleted or
    changed"."""
    user_id = _approved(admin, function)
    real_invoke = function.invoke
    if how == "no answer":
        function.fail = TimeoutError("read timed out")
    else:
        error = {
            "grants not all taken back": {
                "errorType": "GrantsUnavailable",
                "errorMessage": "the data service did not take the grants back; ask again",
            },
            "provider did not delete": {"errorType": "IdpError", "errorMessage": "503"},
        }[how]

        def failing(**kwargs):
            if json.loads(kwargs["Payload"])["action"] != "delete-approved-account":
                return real_invoke(**kwargs)
            return {"FunctionError": "Unhandled", "Payload": io.BytesIO(json.dumps(error).encode())}

        function.invoke = failing

    answer = admin.delete(f"/api/users/{user_id}")

    assert answer.status_code == 503, answer.text
    body = answer.json()
    assert body["code"] == "users.delete_unfinished"
    assert body["detail"] == {"user_id": user_id}
    # both accounts are kept
    assert ZHANG in function.approved and _row(user_id) is not None
    # and neither the answer nor the page says that nothing changed
    shown = _locale(body["code"])
    for text in (body["message"], shown["en"]):
        assert "nothing was" not in text.lower() and "again" in text
        assert "may have been taken back" in text
    assert "什么都没有" not in shown["zh-CN"] and "再删除一次" in shown["zh-CN"]
    assert "可能已经收回" in shown["zh-CN"]

    # deleting again finishes it
    function.invoke, function.fail = real_invoke, None
    assert admin.delete(f"/api/users/{user_id}").status_code == 200
    assert _row(user_id) is None


def test_a_function_older_than_the_console_is_not_asked_to_delete_and_leave_the_grants(
    admin, function
):
    """An identity function older than the console knows the action and not the key: it refuses
    the key, and that is what keeps it from deleting the account with the grants left behind."""
    user_id = _approved(admin, function)
    real = function._act  # noqa: SLF001 — the stand-in's own dispatch

    def older(event):
        if "grants" in event:
            raise ValueError(f"{event['action']} does not take grants")
        return real(event)

    function._act = older  # noqa: SLF001
    answer = admin.delete(f"/api/users/{user_id}")

    assert answer.status_code == 409, answer.text
    body = answer.json()
    assert body["code"] == "users.identity_function_outdated"
    assert "leave its grants" in body["message"]
    assert ZHANG in function.approved and _row(user_id) is not None


def test_a_function_without_a_data_service_says_nothing_and_neither_does_the_answer(
    admin, function
):
    user_id = _approved(admin, function)
    assert admin.delete(f"/api/users/{user_id}").json() == {"ok": True, "identity": "deleted"}


@pytest.mark.parametrize("said", [True, -1, "3", None, 2.0])
def test_a_count_that_is_not_a_count_is_not_passed_on(admin, function, said):
    user_id = _approved(admin, function)
    function.grants = {"grantsRevoked": said}
    assert admin.delete(f"/api/users/{user_id}").json() == {"ok": True, "identity": "deleted"}


# ─── approving ──────────────────────────────────────────────────────────────────


def test_an_approval_says_how_many_grants_an_earlier_account_of_the_name_had_left(admin, function):
    function.apply(ZHANG, "zhangsan")
    function.approval_extra = {"grantsRevoked": 2}

    answer = admin.post(f"/api/users/applications/{ZHANG}/approve", json={})

    assert answer.status_code == 200, answer.text
    assert answer.json()["data_grants_revoked"] == 2
    assert function.asked[-1]["grants"] == "revoke"


def test_an_approval_where_the_function_says_nothing_carries_no_count(admin, function):
    function.apply(ZHANG, "zhangsan")
    answer = admin.post(f"/api/users/applications/{ZHANG}/approve", json={})
    assert answer.status_code == 200 and "data_grants_revoked" not in answer.json()


def test_a_function_older_than_the_console_approves_nobody(admin, function):
    function.apply(ZHANG, "zhangsan")
    real = function._act  # noqa: SLF001

    def older(event):
        if "grants" in event:
            raise ValueError(f"{event['action']} does not take grants")
        return real(event)

    function._act = older  # noqa: SLF001
    answer = admin.post(f"/api/users/applications/{ZHANG}/approve", json={})

    assert answer.status_code == 409, answer.text
    assert answer.json()["code"] == idp_applications.CODE_FUNCTION_OUTDATED
    # still an application, and no console account was made for it
    assert ZHANG in function.waiting
    assert admin.get("/api/users", params={"q": "zhangsan"}).json()["total"] == 0


def _function_raises(function, error_type: str, message: str) -> None:
    """The applications function raised: what the Lambda service hands the console."""
    real_invoke = function.invoke
    error = {"errorType": error_type, "errorMessage": message}

    def failing(**kwargs):
        if json.loads(kwargs["Payload"])["action"] != "approve-application":
            return real_invoke(**kwargs)
        function.asked.append(json.loads(kwargs["Payload"]))
        return {"FunctionError": "Unhandled", "Payload": io.BytesIO(json.dumps(error).encode())}

    function.invoke = failing


def test_an_approval_refused_because_the_grants_cannot_be_asked_about_says_so(admin, function):
    """When the provider's function cannot ask the data service about the grants it approves
    nobody, and the page names the data service. "The unified sign-in's administration
    function cannot be reached" would send the administrator to look at the wrong service:
    the unified sign-in answered; what could not be asked is the data service. It is what an
    administrator reads for the minutes of an upgrade between the identity stack's update
    and the data service's, too."""
    function.apply(ZHANG, "zhangsan")
    _function_raises(
        function, "GrantsUnavailable",
        "the data service has no function coa3-v3-account-grants yet, so the grants cannot be "
        "taken back: update the data service's stacks (the namespace stack), then ask again",
    )

    answer = admin.post(f"/api/users/applications/{ZHANG}/approve", json={})

    assert answer.status_code == 503, answer.text
    body = answer.json()
    assert body["code"] == "applications.data_grants_unavailable"
    assert "data service" in body["message"] and "nothing was changed" in body["message"]
    # nobody was let in, and no console account was made
    assert ZHANG in function.waiting
    assert admin.get("/api/users", params={"q": "zhangsan"}).json()["total"] == 0
    # what the page shows names the data service, in both languages, and not the sign-in
    shown = _locale(body["code"])
    assert "data service" in shown["en"] and "nothing was changed" in shown["en"]
    assert "数据服务里的授权" in shown["zh-CN"] and "什么都没有改动" in shown["zh-CN"]
    assert "sign-in" not in shown["en"] and "统一登录" not in shown["zh-CN"]


@pytest.mark.parametrize("how", ["no answer", "another error of the function"])
def test_a_unified_sign_in_that_cannot_be_reached_still_says_that(admin, function, how):
    function.apply(ZHANG, "zhangsan")
    if how == "no answer":
        function.fail = TimeoutError("read timed out")
    else:
        _function_raises(function, "IdpError", "503")

    answer = admin.post(f"/api/users/applications/{ZHANG}/approve", json={})

    assert answer.status_code == 503, answer.text
    assert answer.json()["code"] == "applications.unavailable"
    assert "统一登录" in _locale("applications.unavailable")["zh-CN"]


def test_a_refusal_that_only_mentions_the_grants_is_still_a_refusal(admin, function):
    """Only the function's own error type counts: a sentence is not a reason."""
    function.apply(ZHANG, "zhangsan")
    _function_raises(function, "ValueError", "GrantsUnavailable: not really")
    answer = admin.post(f"/api/users/applications/{ZHANG}/approve", json={})
    assert (answer.status_code, answer.json()["code"]) == (409, "applications.refused")


def test_the_whole_walk_a_login_name_deleted_and_approved_again(admin, function):
    """The whole case, as the console sees it: both decisions go through the function with the
    key, and the administrator is told what was taken back at each."""
    user_id = _approved(admin, function)
    function.grants = {"grantsRevoked": 2}
    assert admin.delete(f"/api/users/{user_id}").json()["data_grants_revoked"] == 2

    function.apply(ZHANG, "zhangsan")  # somebody else, the same login name
    function.approval_extra = {"grantsRevoked": 0}
    again = admin.post(f"/api/users/applications/{ZHANG}/approve", json={})

    assert again.status_code == 200 and again.json()["data_grants_revoked"] == 0
    decisions = [event for event in function.asked if event["action"] != "list-applications"]
    assert [event["grants"] for event in decisions] == ["revoke", "revoke"]
    assert again.json()["id"] != user_id
    assert ADMIN["username"] == function.asked[-1]["by"]
