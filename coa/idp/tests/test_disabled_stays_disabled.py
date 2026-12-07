# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A disabled account does not come back by itself.

The rule: an account somebody disabled may sign in again only after an explicit act that
is about letting a person in - ``enable-user`` for the account itself, or, once the account
was deleted, opening another one (an operator's ``add-user``, an administrator's approval of
a new application, the deployment naming its first administrator). Nothing that is about
something else - a password, a group, an address, a deployment, a sweep - is such an act.

``test_user_actions.py``, ``test_idp_init.py`` and ``test_applications.py`` hold the rule action
by action; these walk the paths on which an account could come back.
"""

from __future__ import annotations

import time

import idp_init
import pytest

from .test_handler import ADMIN_EMAIL, ADMIN_PASSWORD, handler_module, secrets_manager  # noqa: F401 - fixtures

LAUNCHPAD_ORIGIN = "https://198.51.100.8:8443"
LOGIN = "analyst"


@pytest.fixture()
def realm(handler_module, monkeypatch):  # noqa: F811 - the fixture imported above
    """An initialized realm of a deployment that has a console, with one operator-opened account."""
    monkeypatch.setenv("IDP_LAUNCHPAD_ORIGIN", LAUNCHPAD_ORIGIN)
    monkeypatch.setenv("IDP_LOGIN_SECRET_PREFIX", "coa-dev/idp/login/")
    handler_module.handler({"action": "initialize"}, None)
    handler_module.handler({"action": "add-user", "username": LOGIN, "email": "analyst@example.com"}, None)
    return handler_module


def _named(keycloak, username):
    return [user for user in keycloak.users.values() if user["username"] == username]


def _approved_application(realm, keycloak, name):
    """An account that came in through the application page and was approved; its id."""
    applicant = keycloak.register(name)
    realm.applications_handler(
        {"action": "approve-application", "id": applicant, "username": name, "groups": ["launchpad-users"]}, None
    )
    return applicant


class TestNoActionAboutSomethingElseEnables:
    def test_every_other_action_run_against_a_disabled_account_leaves_it_disabled(self, realm, keycloak):
        """Each action that can touch an existing account, one after the other; then what was sent is read."""
        (first_admin,) = _named(keycloak, ADMIN_EMAIL)
        realm.handler({"action": "disable-user", "username": LOGIN}, None)
        realm.handler({"action": "disable-user", "email": ADMIN_EMAIL}, None)
        keycloak.log.clear()

        realm.handler({"action": "initialize"}, None)
        realm.handler({"action": "initialize", "resetAdminPassword": True}, None)
        realm.handler(
            {
                "action": "add-user",
                "username": LOGIN,
                "email": "analyst.new@example.com",
                "resetPassword": True,
                "groups": ["launchpad-users", "Admin", "launchpad-admins"],
            },
            None,
        )
        realm.handler({"action": "remove-from-group", "username": LOGIN, "group": "Admin"}, None)
        realm.handler({"action": "get-user", "username": LOGIN}, None)
        realm.directory_handler({"action": "get-user", "username": LOGIN}, None)
        realm.applications_handler({"action": "sweep-applications"}, None)
        realm.applications_handler({"action": "list-applications"}, None)
        realm.handler({"action": "set-applications", "open": True}, None)

        sent = [
            (method, path)
            for method, path, body in keycloak.log
            if method != "GET" and "/users" in path and isinstance(body, dict) and "enabled" in body
        ]
        assert sent == []
        assert _named(keycloak, LOGIN)[0]["enabled"] is False
        assert keycloak.users[first_admin["id"]]["enabled"] is False

    def test_the_only_writer_of_enabled_for_an_existing_account_is_set_user_enabled(self):
        """Read off the source: an account update is built by ``account_update``, which cannot carry it."""
        update = idp_init.account_update({"id": "1", "username": "a", "enabled": True}, email="a@example.com")
        assert update == {"id": "1", "username": "a", "email": "a@example.com"}
        with pytest.raises(TypeError):
            # Naming it as a change is refused too: there is no way to pass it through.
            idp_init.account_update({"id": "1"}, enabled=True)


class TestADeletedAccountIsAnotherAccount:
    """Deleting a disabled account frees its login name. Whoever takes the name next is let in by
    an explicit act - never by what was left of the disabled one."""

    def test_an_approved_account_disabled_and_deleted_applies_again_and_waits_like_anybody(self, realm, keycloak):
        first = _approved_application(realm, keycloak, "zhangsan")
        realm.handler({"action": "disable-user", "username": "zhangsan"}, None)
        deleted = realm.applications_handler(
            {"action": "delete-approved-account", "id": first, "username": "zhangsan", "by": "local-admin"}, None
        )
        assert deleted["deleted"] is True and _named(keycloak, "zhangsan") == []

        second = keycloak.register("zhangsan")  # the same person, on the application page, with a new password

        # It is an application: no role, no address. The sign-in flow refuses such an account.
        assert second != first
        assert keycloak.approved("zhangsan") is False and not keycloak.users[second].get("email")
        # Nothing but a decision lets it in: not a deployment, not the sweep, and an operator's
        # add-user does not take the name over either.
        realm.handler({"action": "initialize"}, None)
        realm.applications_handler({"action": "sweep-applications"}, None)
        with pytest.raises(ValueError, match="never approved"):
            realm.handler({"action": "add-user", "username": "zhangsan", "resetPassword": True}, None)
        assert keycloak.approved("zhangsan") is False and not keycloak.users[second].get("email")
        listed = realm.applications_handler({"action": "list-applications"}, None)["applications"]
        assert [entry["username"] for entry in listed] == ["zhangsan"]

        # The administrator's approval is that decision.
        realm.applications_handler({"action": "approve-application", "id": second, "username": "zhangsan"}, None)
        assert keycloak.approved("zhangsan") is True

    @pytest.mark.parametrize("how", ["rejected", "swept"])
    def test_a_disabled_application_that_is_removed_frees_the_name_for_another_application(self, realm, keycloak, how):
        old = int((time.time() - 30 * 86400) * 1000)
        applicant = keycloak.register("lisi", created_ms=old)
        keycloak.users[applicant]["enabled"] = False
        if how == "rejected":
            realm.applications_handler({"action": "reject-application", "id": applicant, "username": "lisi"}, None)
        else:
            assert realm.applications_handler({"action": "sweep-applications"}, None)["expired"] == 1
        assert _named(keycloak, "lisi") == []

        again = keycloak.register("lisi")

        assert again != applicant and keycloak.approved("lisi") is False
        realm.handler({"action": "initialize"}, None)
        assert keycloak.approved("lisi") is False  # it waits for an administrator, as the first one did

    def test_an_operator_who_deletes_and_opens_the_name_again_opens_another_account(self, realm, keycloak):
        (before,) = _named(keycloak, LOGIN)
        realm.handler({"action": "disable-user", "username": LOGIN}, None)
        realm.handler({"action": "delete-user", "username": LOGIN}, None)
        # Deleted is not enabled: there is nothing to sign in to, and nothing that runs by itself makes it again.
        realm.handler({"action": "initialize"}, None)
        realm.applications_handler({"action": "sweep-applications"}, None)
        assert _named(keycloak, LOGIN) == []
        assert realm.handler({"action": "enable-user", "username": LOGIN}, None)["found"] is False

        answer = realm.handler({"action": "add-user", "username": LOGIN, "email": "analyst@example.com"}, None)

        # The operator's own act, and the answer says what it was: an account was created.
        (after,) = _named(keycloak, LOGIN)
        assert (answer["created"], answer["enabled"]) == (True, True) and after["id"] != before["id"]
        assert keycloak.passwords[after["id"]]["temporary"] is True

    def test_a_first_administrator_disabled_and_then_deleted_is_made_again_by_the_deployment_that_names_it(
        self, realm, keycloak
    ):
        """Kept as it is, on purpose: the deployment names its first administrator, and a run makes
        the account when there is none (``test_an_administrator_made_again_while_the_group_exists_is_put_in``).
        Disabling is what stops the first administrator across deployments; deleting it does not.
        What holds for the account that is made: it is another account, the run says it made one,
        and its password is the initial one again, which only gets somebody in once."""
        (before,) = _named(keycloak, ADMIN_EMAIL)
        realm.handler({"action": "disable-user", "email": ADMIN_EMAIL}, None)
        assert realm.handler({"action": "initialize"}, None)["adminEnabled"] is False  # disabled: it stays so
        realm.handler({"action": "delete-user", "email": ADMIN_EMAIL}, None)

        summary = realm.handler({"action": "initialize"}, None)

        (after,) = _named(keycloak, ADMIN_EMAIL)
        assert after["id"] != before["id"]
        assert (summary["adminUserCreated"], summary["adminEnabled"]) == (True, True)
        assert keycloak.passwords[after["id"]] == {"type": "password", "value": ADMIN_PASSWORD, "temporary": True}


class TestWhatIsStillServedAfterADisabling:
    def test_the_proxy_s_token_bounds_how_long_the_mcp_endpoint_still_serves_a_disabled_account(self, realm, keycloak):
        """The MCP endpoint verifies the proxy's token offline, so one issued before the disabling
        is accepted until it expires. That window is the token's lifetime, an hour; disabling ends
        the account's sessions, so no later token is issued (the gate checks the refusal on the
        real image). Raising the lifetime widens the window: this is where that is noticed."""
        assert idp_init.MCP_TOKEN_LIFESPAN_S == 3600
        client = keycloak.client("coa-mcp-cli")
        assert client["attributes"]["access.token.lifespan"] == "3600"
        (user,) = _named(keycloak, LOGIN)

        realm.handler({"action": "disable-user", "username": LOGIN}, None)

        assert keycloak.logouts == [user["id"]]
