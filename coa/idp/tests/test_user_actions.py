# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Disabling, enabling and looking up an account: what an application that manages its own users asks for."""

from __future__ import annotations

import json
import logging

import pytest
import registration

from .test_handler import handler_module, secrets_manager  # noqa: F401 - fixtures

LOGIN = "analyst"
EMAIL = "analyst@example.com"


@pytest.fixture()
def realm(handler_module):  # noqa: F811 - the fixture imported above
    handler_module.handler({"action": "initialize"}, None)
    handler_module.handler(
        {"action": "add-user", "username": LOGIN, "email": EMAIL, "groups": ["launchpad-users"]}, None
    )
    return handler_module


def _user(keycloak, email=EMAIL):
    return next(u for u in keycloak.users.values() if u["email"] == email)


class TestDisableAndEnable:
    def test_disable_switches_the_account_off_and_ends_its_sessions(self, realm, keycloak):
        response = realm.handler({"action": "disable-user", "email": " Analyst@Example.com "}, None)

        assert response == {"username": LOGIN, "email": EMAIL, "found": True, "enabled": False}
        user = _user(keycloak)
        assert user["enabled"] is False
        assert keycloak.logouts == [user["id"]]
        # Nothing else about the account changes: same address, still verified, same groups.
        assert user["email"] == EMAIL
        assert user["emailVerified"] is True
        assert keycloak.group_names_of(EMAIL) == ["launchpad-users"]

    def test_disabling_again_ends_whatever_sessions_there_are_without_rewriting_the_account(self, realm, keycloak):
        realm.handler({"action": "disable-user", "email": EMAIL}, None)
        keycloak.log.clear()

        response = realm.handler({"action": "disable-user", "email": EMAIL}, None)

        assert response == {"username": LOGIN, "email": EMAIL, "found": True, "enabled": False}
        user_id = _user(keycloak)["id"]
        assert keycloak.writes() == [("POST", f"/platform/users/{user_id}/logout")]

    def test_enable_switches_it_on_again_and_ends_no_session(self, realm, keycloak):
        realm.handler({"action": "disable-user", "email": EMAIL}, None)
        keycloak.logouts.clear()

        response = realm.handler({"action": "enable-user", "email": EMAIL}, None)

        assert response == {"username": LOGIN, "email": EMAIL, "found": True, "enabled": True}
        assert _user(keycloak)["enabled"] is True
        assert keycloak.logouts == []

    def test_enabling_an_enabled_account_writes_nothing(self, realm, keycloak):
        keycloak.log.clear()
        realm.handler({"action": "enable-user", "email": EMAIL}, None)
        assert keycloak.writes() == []

    @pytest.mark.parametrize("action", ["disable-user", "enable-user"])
    def test_an_unknown_account_is_reported_not_created(self, realm, keycloak, action):
        users_before = dict(keycloak.users)
        keycloak.log.clear()

        response = realm.handler({"action": action, "email": "nobody@example.com"}, None)

        assert response == {"email": "nobody@example.com", "found": False, "enabled": None}
        assert keycloak.writes() == []
        assert keycloak.users == users_before

    def test_only_the_named_account_is_touched(self, realm, keycloak):
        admin_before = dict(_user(keycloak, "admin@example.com"))
        realm.handler({"action": "disable-user", "email": EMAIL}, None)
        assert _user(keycloak, "admin@example.com") == admin_before

    def test_the_password_of_a_disabled_account_and_its_stored_secret_are_left_alone(
        self,
        realm,
        keycloak,
        secrets_manager,  # noqa: F811
    ):
        user_id = _user(keycloak)["id"]
        password_before = dict(keycloak.passwords[user_id])
        secrets_before = dict(secrets_manager.values)

        realm.handler({"action": "disable-user", "email": EMAIL}, None)
        realm.handler({"action": "enable-user", "email": EMAIL}, None)

        assert keycloak.passwords[user_id] == password_before
        assert secrets_manager.values == secrets_before

    def test_a_password_reset_leaves_a_disabled_account_disabled(
        self,
        realm,
        keycloak,
        secrets_manager,  # noqa: F811
    ):
        """A reset is a new password, not leave to sign in again."""
        realm.handler({"action": "disable-user", "username": LOGIN}, None)
        user_id = _user(keycloak)["id"]
        password_before = dict(keycloak.passwords[user_id])

        response = realm.handler({"action": "add-user", "username": LOGIN, "resetPassword": True}, None)

        assert _user(keycloak)["enabled"] is False
        # The reset itself is done, and the answer says the account it was done for is switched off.
        assert response["created"] is False and response["enabled"] is False
        assert keycloak.passwords[user_id] != password_before
        assert keycloak.passwords[user_id]["value"] == secrets_manager.values[response["passwordSecretName"]]

    @pytest.mark.parametrize(
        "asked",
        [
            {},
            {"resetPassword": True},
            {"groups": ["launchpad-users", "analysts"]},
            {"email": "analyst.new@example.com"},
            {"email": "analyst.new@example.com", "groups": ["analysts"], "resetPassword": True},
        ],
        ids=["named again", "reset", "groups", "another address", "everything at once"],
    )
    def test_no_form_of_add_user_enables_a_disabled_account(self, realm, keycloak, asked):
        realm.handler({"action": "disable-user", "username": LOGIN}, None)
        keycloak.log.clear()

        response = realm.handler({"action": "add-user", "username": LOGIN, **asked}, None)

        user = next(u for u in keycloak.users.values() if u["username"] == LOGIN)
        assert user["enabled"] is False and response["enabled"] is False
        # What was asked for is done all the same: the address and the groups are the account's.
        assert user["email"] == asked.get("email", EMAIL)
        assert set(asked.get("groups", [])) <= set(keycloak.group_names_of(user["email"]))
        # Nothing this action sends says "enabled" about the account: only enable-user and disable-user do.
        assert [path for method, path, body in keycloak.log if method != "GET" and "enabled" in (body or {})] == []

    def test_a_disabled_account_that_lost_its_marks_gets_them_back_and_stays_disabled(self, realm, keycloak):
        """The repairs add-user makes (verified address, pending verification, the role) are not an enabling."""
        user = _user(keycloak)
        user.update(enabled=False, emailVerified=False, requiredActions=["VERIFY_EMAIL", "UPDATE_PASSWORD"])
        keycloak.user_roles[user["id"]].discard("approved")

        realm.handler({"action": "add-user", "username": LOGIN}, None)

        user = _user(keycloak)
        assert (user["emailVerified"], user["requiredActions"]) == (True, ["UPDATE_PASSWORD"])
        assert keycloak.approved(LOGIN) is True
        assert user["enabled"] is False

    def test_an_account_disabled_while_add_user_runs_is_not_switched_on_by_it(self, realm, keycloak, monkeypatch):
        """add-user read the account while it was enabled; what it writes must not send that back."""
        real = registration.is_approved

        def disabled_meanwhile(admin, realm_name, user_id):
            keycloak.users[user_id]["enabled"] = False  # disable-user, between the read and the write
            return real(admin, realm_name, user_id)

        monkeypatch.setattr(registration, "is_approved", disabled_meanwhile)
        response = realm.handler(
            {"action": "add-user", "username": LOGIN, "email": "analyst.new@example.com", "resetPassword": True}, None
        )

        user = next(u for u in keycloak.users.values() if u["username"] == LOGIN)
        assert (user["email"], user["enabled"]) == ("analyst.new@example.com", False)
        assert response["enabled"] is False  # as the account is after the action, not as it was read

    def test_enable_user_is_what_lets_a_reset_account_sign_in(self, realm, keycloak):
        realm.handler({"action": "disable-user", "username": LOGIN}, None)
        realm.handler({"action": "add-user", "username": LOGIN, "resetPassword": True}, None)
        user_id = _user(keycloak)["id"]
        reset_to = dict(keycloak.passwords[user_id])

        response = realm.handler({"action": "enable-user", "username": LOGIN}, None)

        assert response == {"username": LOGIN, "email": EMAIL, "found": True, "enabled": True}
        assert _user(keycloak)["enabled"] is True and keycloak.passwords[user_id] == reset_to

    def test_add_user_says_an_account_it_made_or_found_enabled_is_enabled(self, realm):
        made = realm.handler({"action": "add-user", "username": "newcomer"}, None)
        found = realm.handler({"action": "add-user", "username": LOGIN}, None)
        assert (made["created"], made["enabled"]) == (True, True)
        assert (found["created"], found["enabled"]) == (False, True)

    @pytest.mark.parametrize("action", ["disable-user", "enable-user", "get-user"])
    def test_a_malformed_address_is_refused(self, realm, action):
        with pytest.raises(ValueError, match="not an e-mail address"):
            realm.handler({"action": action, "email": "not-an-address"}, None)


class TestGetUser:
    def test_it_says_which_account_whether_it_can_sign_in_and_its_groups(self, realm, keycloak, caplog):
        with caplog.at_level(logging.INFO):
            response = realm.handler({"action": "get-user", "email": EMAIL}, None)
        assert response == {
            "username": LOGIN,
            "email": EMAIL,
            "exists": True,
            "id": _user(keycloak)["id"],
            "enabled": True,
            "emailVerified": True,
            "approved": True,
            "groups": ["launchpad-users"],
            "groupPaths": ["/launchpad-users"],
        }
        # Nothing about credentials is in the answer or the log.
        assert "password" not in json.dumps(response).lower()
        assert "credential" not in caplog.text.lower()

    def test_a_group_nested_under_another_is_told_by_its_path(self, realm, keycloak):
        """`groups` cannot tell `/launchpad-users/launchpad-admins` from `/launchpad-admins`; `groupPaths` does."""
        import uuid

        nested = str(uuid.uuid4())
        keycloak.groups[nested] = {
            "id": nested,
            "name": "launchpad-admins",
            "path": "/launchpad-users/launchpad-admins",
        }
        keycloak.memberships[_user(keycloak)["id"]].add(nested)

        response = realm.handler({"action": "get-user", "email": EMAIL}, None)

        assert response["groups"] == ["launchpad-admins", "launchpad-users"]
        assert response["groupPaths"] == ["/launchpad-users", "/launchpad-users/launchpad-admins"]

    def test_it_follows_a_disable_and_a_second_group(self, realm):
        realm.handler({"action": "add-user", "username": LOGIN, "groups": ["Analysts"]}, None)
        realm.handler({"action": "disable-user", "email": EMAIL}, None)
        response = realm.handler({"action": "get-user", "email": EMAIL}, None)
        assert response["enabled"] is False
        assert response["groups"] == ["Analysts", "launchpad-users"]

    def test_an_account_whose_address_nobody_vouched_for_is_reported_as_such(self, realm, keycloak):
        _user(keycloak)["emailVerified"] = False
        response = realm.handler({"action": "get-user", "email": EMAIL}, None)
        assert response["emailVerified"] is False

    def test_an_address_deleted_and_opened_again_is_another_account(self, realm):
        """The number is the token's ``sub``: an application that keyed a person by it sees a different one."""
        first = realm.handler({"action": "get-user", "email": EMAIL}, None)["id"]
        assert first == realm.handler({"action": "get-user", "email": EMAIL}, None)["id"]
        realm.handler({"action": "disable-user", "email": EMAIL}, None)
        assert realm.handler({"action": "get-user", "email": EMAIL}, None)["id"] == first
        realm.handler({"action": "delete-user", "email": EMAIL}, None)
        realm.handler({"action": "add-user", "username": LOGIN, "email": EMAIL}, None)
        second = realm.handler({"action": "get-user", "email": EMAIL}, None)["id"]
        assert isinstance(second, str) and second and second != first

    def test_an_unknown_account_is_just_absent_and_nothing_is_written(self, realm, keycloak):
        keycloak.log.clear()
        response = realm.handler({"action": "get-user", "email": "nobody@example.com"}, None)
        assert response == {"email": "nobody@example.com", "exists": False}
        assert keycloak.writes() == []


def test_an_unknown_action_names_the_user_actions(handler_module):  # noqa: F811
    with pytest.raises(ValueError, match="add-/delete-/disable-/enable-/get-user"):
        handler_module.handler({"action": "suspend-user"}, None)


# ── the read-only function: get-user and nothing else ────────────────────────

EVERY_OTHER_ACTION = [
    "initialize",
    "add-user",
    "delete-user",
    "disable-user",
    "enable-user",
    "add-service-identity",
    "rotate-service-identity",
    "disable-service-identity",
    "enable-service-identity",
    "delete-service-identity",
    "set-service-identity-limits",
    "ensure-login-client",
    "rotate-login-client",
    "delete-login-client",
    "GET-USER",
    "get-user ",
    "get-users",
    "",
    None,
]


class TestDirectoryFunction:
    def test_it_gives_the_administration_functions_answer(self, realm, keycloak):
        asked = {"action": "get-user", "email": EMAIL}
        answer = realm.directory_handler(dict(asked), None)
        assert answer == realm.handler(dict(asked), None)
        assert answer["exists"] is True and answer["enabled"] is True and answer["id"] == _user(keycloak)["id"]
        realm.handler({"action": "disable-user", "email": EMAIL}, None)
        assert realm.directory_handler(dict(asked), None)["enabled"] is False
        assert realm.directory_handler({"action": "get-user", "email": "nobody@example.com"}, None) == {
            "email": "nobody@example.com",
            "exists": False,
        }

    def test_it_writes_nothing(self, realm, keycloak, secrets_manager):  # noqa: F811
        keycloak.log.clear()
        stored = dict(secrets_manager.values)
        realm.directory_handler({"action": "get-user", "email": EMAIL}, None)
        assert keycloak.writes() == []
        assert secrets_manager.values == stored and secrets_manager.deleted == []

    @pytest.mark.parametrize("action", EVERY_OTHER_ACTION)
    def test_every_other_action_is_refused_before_anything_is_contacted(self, realm, keycloak, action):
        keycloak.log.clear()
        tokens = keycloak.token_requests
        event = {"action": action, "email": EMAIL, "name": "launchpad", "clientId": "reports-web"}
        with pytest.raises(ValueError, match="get-user only"):
            realm.directory_handler(event, None)
        assert keycloak.log == [] and keycloak.token_requests == tokens
        assert _user(keycloak)["enabled"] is True

    def test_an_event_without_an_action_is_refused(self, realm):
        with pytest.raises(ValueError, match="get-user only"):
            realm.directory_handler({"email": EMAIL}, None)

    @pytest.mark.parametrize("request_type", ["Create", "Update", "Delete"])
    def test_it_is_not_a_custom_resource(self, realm, keycloak, request_type):
        """A CloudFormation event runs the initializer in the administration function; here it does nothing."""
        keycloak.log.clear()
        realm.sent.clear()
        event = {"RequestType": request_type, "action": "get-user", "email": EMAIL, "ResponseURL": "https://x.invalid"}
        with pytest.raises(ValueError, match="get-user only"):
            realm.directory_handler(event, None)
        assert keycloak.log == [] and realm.sent == []

    @pytest.mark.parametrize(
        "extra",
        [{"resetPassword": True}, {"groups": ["Admin"]}, {"enabled": False}, {"password": "x"}],
    )
    def test_nothing_rides_along_with_the_question(self, realm, keycloak, extra):
        keycloak.log.clear()
        with pytest.raises(ValueError, match="get-user does not take"):
            realm.directory_handler({"action": "get-user", "email": EMAIL, **extra}, None)
        assert keycloak.log == []

    @pytest.mark.parametrize("email", [7, ["a@example.com"], {"$ne": ""}])
    def test_the_address_is_a_string(self, realm, keycloak, email):
        keycloak.log.clear()
        with pytest.raises(ValueError, match="must be a string"):
            realm.directory_handler({"action": "get-user", "email": email}, None)
        with pytest.raises(ValueError, match="not an e-mail address"):
            realm.directory_handler({"action": "get-user", "email": "not-an-address"}, None)
        assert keycloak.log == []

    def test_the_account_may_be_named_by_its_login_name_instead(self, realm, keycloak):
        by_name = realm.directory_handler({"action": "get-user", "username": LOGIN}, None)
        by_address = realm.directory_handler({"action": "get-user", "email": EMAIL}, None)
        assert by_name == by_address
        assert (by_name["username"], by_name["email"], by_name["id"]) == (LOGIN, EMAIL, _user(keycloak)["id"])
        for neither_or_both in ({}, {"username": LOGIN, "email": EMAIL}):
            with pytest.raises(ValueError, match="one of the two"):
                realm.directory_handler({"action": "get-user", **neither_or_both}, None)

    def test_its_log_says_that_somebody_was_asked_about_not_who(self, realm, caplog):
        with caplog.at_level(logging.INFO):
            realm.directory_handler({"action": "get-user", "email": EMAIL}, None)
        assert "idp_directory_get-user" in caplog.text
        assert EMAIL not in caplog.text and "analyst" not in caplog.text

    def test_it_needs_only_the_address_of_the_provider_and_the_bootstrap_credential(
        self,
        realm,
        monkeypatch,
    ):
        """What the infrastructure gives the read-only function: no password secret, no prefix it could write under."""
        for name in [n for n in __import__("os").environ if n.startswith("IDP_")]:
            if name not in {
                "IDP_INTERNAL_URL",
                "IDP_ENTRY_ORIGIN",
                "IDP_BOOTSTRAP_CLIENT_ID",
                "IDP_BOOTSTRAP_SECRET_ARN",
            }:
                monkeypatch.delenv(name)
        assert realm.directory_handler({"action": "get-user", "email": EMAIL}, None)["exists"] is True


# ── the login name and the address are two things ────────────────────────────


class TestLoginNameAndAddress:
    """An ordinary account is opened under a login name; its address is optional, and the two are kept apart."""

    def test_without_an_address_the_account_gets_the_made_up_one_as_the_first_administrator_does(
        self,
        realm,
        keycloak,
        secrets_manager,  # noqa: F811
    ):
        response = realm.handler({"action": "add-user", "username": "zhang.wei"}, None)

        assert response == {
            "username": "zhang.wei",
            "email": "zhang.wei@platform.invalid",
            "created": True,
            "enabled": True,
            "groups": [],
            "passwordSecretName": "coa-dev/idp/users/zhang.wei",
        }
        user = next(u for u in keycloak.users.values() if u["username"] == "zhang.wei")
        # Marked verified: an account without a verified address cannot sign in, and nobody can own this one.
        assert (user["email"], user["emailVerified"], user["enabled"]) == ("zhang.wei@platform.invalid", True, True)
        assert keycloak.passwords[user["id"]]["temporary"] is True
        assert "coa-dev/idp/users/zhang.wei" in secrets_manager.values
        # The same rule the first administrator's account follows.
        import idp_init

        assert idp_init.placeholder_email("zhang.wei") == user["email"]

    @pytest.mark.parametrize(
        "event",
        [
            {"email": EMAIL},  # an address and no login name
            {"email": "new.person@example.com", "groups": []},
            {},
            {"username": ""},
            {"username": None},
            {"username": 7},
        ],
    )
    def test_a_login_name_is_required(self, realm, keycloak, event):
        users_before = dict(keycloak.users)
        keycloak.log.clear()
        with pytest.raises(ValueError, match="a login name is required"):
            realm.handler({"action": "add-user", **event}, None)
        assert keycloak.log == [] and keycloak.users == users_before

    @pytest.mark.parametrize(
        ("username", "message"),
        [
            ("zhang.wei@example.com", "must not be an e-mail address"),
            ("@zhang", "must not be an e-mail address"),
            ("zw", "3 to 32 characters"),
            ("张伟", "3 to 32 characters"),
            ("zhang wei", "3 to 32 characters"),
            ("-zhang", "3 to 32 characters"),
            ("a" * 33, "3 to 32 characters"),
            ("zhang/wei", "3 to 32 characters"),
            ("service-account-coa-web", "the provider's own"),
        ],
    )
    def test_the_login_name_is_a_plain_name_and_never_an_address(self, realm, keycloak, username, message):
        keycloak.log.clear()
        with pytest.raises(ValueError, match=message):
            realm.handler({"action": "add-user", "username": username}, None)
        assert keycloak.log == []

    def test_the_login_name_is_lower_cased(self, realm, keycloak):
        response = realm.handler({"action": "add-user", "username": " Zhang.Wei "}, None)
        assert response["username"] == "zhang.wei"
        assert response["passwordSecretName"] == "coa-dev/idp/users/zhang.wei"

    def test_asking_again_without_the_address_keeps_the_address_the_account_has(self, realm, keycloak):
        """Resetting a password or adding a group must not turn a real address back into the made-up one."""
        before = dict(_user(keycloak))
        response = realm.handler({"action": "add-user", "username": LOGIN, "resetPassword": True}, None)
        assert response["email"] == EMAIL and response["created"] is False
        assert _user(keycloak)["email"] == before["email"] == EMAIL

    def test_an_address_given_later_replaces_the_made_up_one_and_the_account_stays_the_same(self, realm, keycloak):
        first = realm.handler({"action": "add-user", "username": "zhang.wei"}, None)
        user_id = next(u["id"] for u in keycloak.users.values() if u["username"] == "zhang.wei")
        password = dict(keycloak.passwords[user_id])

        second = realm.handler({"action": "add-user", "username": "zhang.wei", "email": "Zhang.Wei@Example.com"}, None)

        assert (first["created"], second["created"]) == (True, False)
        assert second["email"] == "zhang.wei@example.com" and second["passwordSecretName"] is None
        user = keycloak.users[user_id]
        assert (user["username"], user["email"], user["emailVerified"]) == ("zhang.wei", "zhang.wei@example.com", True)
        assert keycloak.passwords[user_id] == password
        assert realm.handler({"action": "get-user", "email": "zhang.wei@platform.invalid"}, None)["exists"] is False

    def test_an_address_that_is_another_accounts_is_refused(self, realm, keycloak, secrets_manager):  # noqa: F811
        with pytest.raises(ValueError, match="already belongs to another account"):
            realm.handler({"action": "add-user", "username": "zhang.wei", "email": EMAIL}, None)
        assert all(u["username"] != "zhang.wei" for u in keycloak.users.values())
        # and no password was stored for the account that was not opened
        assert not [name for name in secrets_manager.values if name.endswith("zhang.wei")]

    def test_an_existing_account_cannot_take_another_accounts_address_either(self, realm, keycloak, secrets_manager):  # noqa: F811
        realm.handler({"action": "add-user", "username": "zhang.wei"}, None)
        stored = dict(secrets_manager.values)
        with pytest.raises(ValueError, match="already belongs to another account"):
            realm.handler({"action": "add-user", "username": "zhang.wei", "email": EMAIL, "resetPassword": True}, None)
        assert secrets_manager.values == stored  # the reset that was asked along with it did not happen
        assert next(u for u in keycloak.users.values() if u["username"] == "zhang.wei")["email"].endswith(".invalid")

    @pytest.mark.parametrize(
        "address", ["zhang.wei@platform.invalid", "analyst@platform.invalid", "X@PLATFORM.INVALID"]
    )
    def test_a_made_up_address_cannot_be_given_by_hand(self, realm, keycloak, address):
        """They are derived from login names: one typed in could be the address of somebody else's account."""
        keycloak.log.clear()
        with pytest.raises(ValueError, match="is not a mailbox"):
            realm.handler({"action": "add-user", "username": "zhang.wei", "email": address}, None)
        assert keycloak.log == []

    @pytest.mark.parametrize("action", ["get-user", "disable-user", "enable-user", "delete-user"])
    def test_every_other_action_names_the_account_by_login_name_or_by_address(self, realm, keycloak, action):
        by_name = realm.handler({"action": action, "username": LOGIN}, None)
        assert (by_name["username"], by_name["email"]) == (LOGIN, EMAIL)
        if action == "delete-user":
            realm.handler({"action": "add-user", "username": LOGIN, "email": EMAIL}, None)
        by_address = realm.handler({"action": action, "email": EMAIL}, None)
        assert (by_address["username"], by_address["email"]) == (LOGIN, EMAIL)
        for neither_or_both in ({}, {"username": LOGIN, "email": EMAIL}):
            with pytest.raises(ValueError, match="one of the two"):
                realm.handler({"action": action, **neither_or_both}, None)

    def test_an_account_without_an_address_is_found_by_its_login_name_and_by_its_made_up_address(self, realm):
        realm.handler({"action": "add-user", "username": "zhang.wei"}, None)
        by_name = realm.handler({"action": "get-user", "username": "zhang.wei"}, None)
        by_address = realm.handler({"action": "get-user", "email": "zhang.wei@platform.invalid"}, None)
        assert by_name == by_address and by_name["exists"] is True and by_name["emailVerified"] is True
        assert realm.handler({"action": "get-user", "username": "nobody"}, None) == {
            "username": "nobody",
            "exists": False,
        }

    def test_deleting_by_address_removes_the_secret_named_by_the_login_name(
        self,
        realm,
        secrets_manager,  # noqa: F811
    ):
        assert "coa-dev/idp/users/analyst" in secrets_manager.values
        response = realm.handler({"action": "delete-user", "email": EMAIL}, None)
        assert response == {"username": LOGIN, "email": EMAIL, "deleted": True}
        assert "coa-dev/idp/users/analyst" not in secrets_manager.values

    @pytest.mark.parametrize(
        ("event", "message"),
        [
            ({"action": "add-user", "username": "ann", "password": "chosen"}, "add-user does not take password"),
            ({"action": "add-user", "username": "ann", "enabled": False}, "add-user does not take enabled"),
            ({"action": "add-user", "username": "ann", "groups": "Admin"}, "groups must be a list"),
            ({"action": "add-user", "username": "ann", "groups": [7]}, "groups must be a list"),
            ({"action": "add-user", "username": "ann", "resetPassword": "yes"}, "resetPassword must be true or false"),
            ({"action": "add-user", "username": "ann", "email": 7}, "must be a string"),
            ({"action": "disable-user", "username": LOGIN, "groups": []}, "disable-user does not take groups"),
        ],
    )
    def test_what_an_event_may_carry_is_checked_before_anything_is_contacted(self, realm, keycloak, event, message):
        keycloak.log.clear()
        with pytest.raises(ValueError, match=message):
            realm.handler(event, None)
        assert keycloak.log == []

    def test_the_first_administrator_can_still_be_named_by_address_alone(self, realm, keycloak):
        """That rule is the deployment's, for one account; it is not what add-user accepts."""
        admin = _user(keycloak, "admin@example.com")
        assert admin["username"] == "admin@example.com"
        assert realm.handler({"action": "get-user", "username": "admin@example.com"}, None)["exists"] is True
