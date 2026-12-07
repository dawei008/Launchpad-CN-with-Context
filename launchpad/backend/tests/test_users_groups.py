"""`GET /api/users/{id}/groups`: the groups an account is in at the identity provider.

The data service grants a role to a person or to a group. The Users page shows, for one
account, the data domains the person reaches — the ones granted to them and the ones
granted to a group they are in, with the group named. The console keeps no groups, so the
page asks this route, which asks the provider's directory (`get-user`, the read the
periodic check makes) and writes nothing.

The function here is the delete suite's stand-in: it answers `get-user` from `directory`.
"""

from __future__ import annotations

import pytest

from tests import accounts
from tests import test_account_applications as applications_suite
from tests import test_users_delete_identity as delete_suite
from tests.test_account_applications import ADMIN, _reconfigured

provider = applications_suite.provider
app = applications_suite.app
admin = applications_suite.admin
function = delete_suite.function

DIRECTORY = {"LAUNCHPAD_OIDC_DIRECTORY_FUNCTION": "coa3-v3-idp-directory"}


def _account(username: str = "lin") -> tuple[str, str]:
    """An approved console account; its id and the address the directory knows it by."""
    user_id = accounts.first_sign_in(username)
    accounts.approve(username)
    return user_id, accounts.email_of(username)


def _held(function, email: str, **answer) -> None:
    function.directory[email] = {"id": "sub-lin", "username": "lin", "enabled": True, **answer}


def _asked(function) -> list[dict]:
    return [event for event in function.asked if event["action"] == "get-user"]


def test_the_groups_are_the_bare_names_the_directory_reports(monkeypatch, app, function):
    user_id, email = _account()
    # a nested group is known to the data service by its own name, as a token lists it; a
    # name may itself hold the path's separator, so it is taken as reported, never cut
    # out of a path
    _held(function, email,
          groups=["launchpad-users", "analysts", "emea/analysts"],
          groupPaths=["/launchpad-users", "/teams/analysts", "/emea~/analysts"])
    with _reconfigured(monkeypatch, **DIRECTORY) as client:
        assert client.post("/api/auth/login", json=ADMIN).status_code == 200
        answer = client.get(f"/api/users/{user_id}/groups")
    assert answer.status_code == 200
    assert answer.json() == {
        "known": True, "groups": ["analysts", "emea/analysts", "launchpad-users"]}
    assert _asked(function) == [{"action": "get-user", "email": email}]


def test_an_account_in_no_group_is_known_to_be_in_none(monkeypatch, app, function):
    user_id, email = _account()
    _held(function, email, groups=[], groupPaths=[])
    with _reconfigured(monkeypatch, **DIRECTORY) as client:
        assert client.post("/api/auth/login", json=ADMIN).status_code == 200
        assert client.get(f"/api/users/{user_id}/groups").json() == {"known": True, "groups": []}


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param({}, id="a function that reports no groups"),
        pytest.param({"groupPaths": ["/launchpad-users"]}, id="paths without names"),
        pytest.param({"groups": "launchpad-users"}, id="names that are not a list"),
    ],
)
def test_what_the_directory_does_not_say_is_not_read_as_no_group(
        monkeypatch, app, function, answer):
    user_id, email = _account()
    _held(function, email, **answer)
    with _reconfigured(monkeypatch, **DIRECTORY) as client:
        assert client.post("/api/auth/login", json=ADMIN).status_code == 200
        assert client.get(f"/api/users/{user_id}/groups").json() == {"known": False, "groups": []}
    assert len(_asked(function)) == 1


def test_an_account_the_directory_does_not_hold_is_not_known(monkeypatch, app, function):
    user_id, _ = _account()
    with _reconfigured(monkeypatch, **DIRECTORY) as client:
        assert client.post("/api/auth/login", json=ADMIN).status_code == 200
        assert client.get(f"/api/users/{user_id}/groups").json() == {"known": False, "groups": []}
    assert len(_asked(function)) == 1


def test_the_groups_of_another_account_that_holds_the_address_now_are_not_this_account_s(
        monkeypatch, app, function):
    # deleted at the provider and opened again under the same address: another identity
    # (its groups must not be shown as the old account's)
    user_id, email = _account()
    _held(function, email, id="somebody-else",
          groups=["finance-team"], groupPaths=["/finance-team"])
    with _reconfigured(monkeypatch, **DIRECTORY) as client:
        assert client.post("/api/auth/login", json=ADMIN).status_code == 200
        assert client.get(f"/api/users/{user_id}/groups").json() == {"known": False, "groups": []}
        # the same identity: its groups
        _held(function, email, groups=["finance-team"], groupPaths=["/finance-team"])
        assert client.get(f"/api/users/{user_id}/groups").json() == {
            "known": True, "groups": ["finance-team"]}


def test_without_a_directory_nobody_is_asked(admin, function):
    user_id, _ = _account()
    function.asked.clear()
    assert admin.get(f"/api/users/{user_id}/groups").json() == {"known": False, "groups": []}
    assert _asked(function) == []


def test_only_an_administrator_reads_it_and_only_of_an_account_that_exists(
        monkeypatch, app, function):
    user_id, email = _account()
    _held(function, email, groups=["launchpad-users"], groupPaths=["/launchpad-users"])
    path = f"/api/users/{user_id}/groups"
    with _reconfigured(monkeypatch, **DIRECTORY) as client:
        # nobody signed in, then a member: refused the same for an account that exists and
        # one that does not, before anything is asked of the directory
        for who in ("nobody", "a member"):
            if who == "a member":
                accounts.member(client, "mei")
            refusals = {client.get(target).status_code
                        for target in (path, "/api/users/no-such-account/groups")}
            assert refusals == ({401} if who == "nobody" else {403}), who
        assert _asked(function) == []
        client.cookies.clear()
        assert client.post("/api/auth/login", json=ADMIN).status_code == 200
        assert client.get("/api/users/no-such-account/groups").status_code == 404
        assert _asked(function) == []
        # (the directory is there to be asked: the administrator's read reaches it)
        assert client.get(path).json() == {"known": True, "groups": ["launchpad-users"]}
        assert len(_asked(function)) == 1
        # a read: no other method exists on the address
        for method in ("post", "put", "patch", "delete"):
            assert getattr(client, method)(path).status_code == 405
