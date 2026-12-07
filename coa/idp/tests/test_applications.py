# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Applications for an account: the gate an unapproved account cannot pass, and deciding an application.

Against the fake Admin API of ``conftest.py``. What a real Keycloak does with the flows built
here (no code for an account without the role, the fields of the form) is the local gate's
(``idp/scripts/verify_applications.py``).
"""

from __future__ import annotations

import json
import logging

import applications
import idp_init
import pytest
import registration

from .test_handler import handler_module, secrets_manager  # noqa: F401 - fixtures

LAUNCHPAD_ORIGIN = "https://198.51.100.8:8443"
DAY_MS = 86_400_000


@pytest.fixture()
def realm(handler_module, monkeypatch):  # noqa: F811 - the fixture imported above
    """An initialized realm of a deployment that has a console, with one operator-opened account."""
    monkeypatch.setenv("IDP_LAUNCHPAD_ORIGIN", LAUNCHPAD_ORIGIN)
    monkeypatch.setenv("IDP_LOGIN_SECRET_PREFIX", "coa-dev/idp/login/")
    handler_module.handler({"action": "initialize"}, None)
    handler_module.handler({"action": "add-user", "username": "analyst", "email": "analyst@example.com"}, None)
    return handler_module


def _user(keycloak, username):
    return next(u for u in keycloak.users.values() if u["username"] == username)


def _shape(keycloak, alias):
    return [
        (e["level"], e.get("providerId") or e["displayName"], e["requirement"])
        for e in keycloak._listing(alias)  # noqa: SLF001 - the fake's own listing
    ]


class TestTheGate:
    def test_the_sign_in_flow_refuses_an_account_without_the_role_after_cookie_and_password_alike(
        self, realm, keycloak
    ):
        assert keycloak.realms["platform"]["browserFlow"] == "platform-browser"
        assert _shape(keycloak, "platform-browser") == [
            (0, "platform-browser-sign-in", "REQUIRED"),
            (1, "auth-cookie", "ALTERNATIVE"),
            (1, "platform-browser-forms", "ALTERNATIVE"),
            (2, "auth-username-password-form", "REQUIRED"),
            (2, "platform-browser-otp", "CONDITIONAL"),
            (3, "conditional-user-configured", "REQUIRED"),
            (3, "auth-otp-form", "REQUIRED"),
            # At the top, after both ways of being recognised: not inside the password branch.
            (0, "platform-browser-gate", "CONDITIONAL"),
            (1, "conditional-user-role", "REQUIRED"),
            (1, "deny-access-authenticator", "REQUIRED"),
            # The same refusal for an account without an address: a step that reads no role.
            (0, "platform-browser-address", "CONDITIONAL"),
            (1, "conditional-user-attribute", "REQUIRED"),
            (1, "deny-access-authenticator", "REQUIRED"),
        ]
        configs = {
            c["config"].get("condUserRole")
            or c["config"].get("attribute_name")
            or c["config"].get("denyErrorMessage"): (c["config"])
            for c in keycloak.flow_configs.values()
        }
        assert configs["approved"] == {"condUserRole": "approved", "negate": "true"}
        # "does not have an e-mail address": only an administrator writes one, an application has none.
        assert configs["email"] == {
            "attribute_name": "email",
            "attribute_expected_value": ".+",
            "regex": "true",
            "not": "true",
        }
        assert "applicationPendingMessage" in configs
        denials = [c for c in keycloak.flow_configs.values() if "denyErrorMessage" in c["config"]]
        assert [c["config"]["denyErrorMessage"] for c in denials].count("applicationPendingMessage") == 2

    def test_registering_creates_the_account_with_its_password_and_signs_nobody_in(self, realm, keycloak):
        assert keycloak.realms["platform"]["registrationFlow"] == "platform-registration"
        assert _shape(keycloak, "platform-registration") == [
            (0, "registration-page-form", "REQUIRED"),
            (1, "registration-user-creation", "REQUIRED"),
            (1, "registration-password-action", "REQUIRED"),
            (0, "deny-access-authenticator", "REQUIRED"),
        ]
        # Without this option Keycloak 26.8 asks for no password while the realm requires a verified address.
        assert {"always_set_password_on_register_form": "true"} in [c["config"] for c in keycloak.flow_configs.values()]

    def test_a_new_realm_is_made_with_the_page_closed_and_it_opens_only_once_the_gate_is_bound(self, realm, keycloak):
        writes = [(method, path, body) for method, path, body in keycloak.log if method != "GET"]
        made = next(i for i, (method, path, _b) in enumerate(writes) if method == "POST" and path == "")
        assert writes[made][2]["registrationAllowed"] is False
        bound = next(
            i
            for i, (method, path, body) in enumerate(writes)
            if method == "PUT" and path == "/platform" and "browserFlow" in (body or {})
        )
        opened = [
            i
            for i, (method, path, body) in enumerate(writes)
            if method == "PUT" and path == "/platform" and (body or {}).get("registrationAllowed") is True
        ]
        assert opened and min(opened) > bound > made

    def test_the_texts_are_in_both_languages_and_chinese_is_the_default(self, realm, keycloak):
        settings = keycloak.realms["platform"]
        assert settings["internationalizationEnabled"] is True
        assert settings["defaultLocale"] == "zh-CN"
        assert sorted(settings["supportedLocales"]) == ["en", "zh-CN"]
        for locale in ("zh-CN", "en"):
            texts = keycloak.localization[locale]
            assert set(registration.MESSAGES[locale]) <= set(texts)
        # "Taken" is one sentence that says nothing about who holds the name or about any address.
        assert "邮箱" not in keycloak.localization["zh-CN"]["usernameExistsMessage"]

    def test_the_password_may_not_be_the_login_name(self, realm, keycloak):
        assert keycloak.realms["platform"]["passwordPolicy"] == "length(12) and notUsername(undefined)"

    def test_nobody_is_asked_to_complete_a_profile(self, realm, keycloak):
        # The contact address is required of an applicant; an operator-opened account has none.
        assert keycloak.required_actions["VERIFY_PROFILE"]["enabled"] is False

    def test_a_second_run_writes_nothing_about_the_gate(self, realm, keycloak):
        keycloak.log.clear()
        summary = realm.handler({"action": "initialize"}, None)
        assert summary["applications"]["gateInstalled"] is False
        assert summary["applications"]["accountsApproved"] == 0
        gate_paths = ("/authentication", "/roles", "/localization", "/role-mappings")
        assert [w for w in keycloak.writes() if any(part in w[1] for part in gate_paths)] == []

    def test_a_flow_somebody_loosened_is_replaced_and_the_realm_bound_to_the_new_one(self, realm, keycloak):
        gate = next(e for e in keycloak.executions["platform-browser"] if e["displayName"] == "platform-browser-gate")
        gate["requirement"] = "DISABLED"

        realm.handler({"action": "initialize"}, None)

        assert keycloak.realms["platform"]["browserFlow"] == "platform-browser-b"
        assert (0, "platform-browser-b-gate", "CONDITIONAL") in _shape(keycloak, "platform-browser-b")
        # The loosened one is gone, with its sub-flows.
        assert not [alias for alias in keycloak.flows if alias.startswith("platform-browser") and "-b" not in alias]

    def test_a_realm_bound_to_the_built_in_flow_again_gets_the_gate_back(self, realm, keycloak):
        keycloak.realms["platform"]["browserFlow"] = "browser"
        keycloak.realms["platform"]["registrationFlow"] = "registration"
        keycloak.realms["platform"]["registrationAllowed"] = True
        applicant = keycloak.register("zhangsan")
        keycloak.log.clear()

        realm.handler({"action": "initialize"}, None)

        assert keycloak.realms["platform"]["browserFlow"] in registration.BROWSER_FLOWS
        assert keycloak.realms["platform"]["registrationFlow"] in registration.REGISTRATION_FLOWS
        # Closed before anything else is touched: the first write of the run.
        first_write = next(body for method, path, body in keycloak.log if method == "PUT" and path == "/platform")
        assert first_write["registrationAllowed"] is False
        # The run that binds the gate approves the accounts an operator vouched for, and no application.
        assert "approved" not in keycloak.user_roles.get(applicant, set())

    def test_the_role_reaches_nobody_through_a_default_or_a_group(self, realm, keycloak):
        group_id = next(i for i, g in keycloak.groups.items() if g["name"] == "Admin")
        keycloak.group_roles[group_id] = {"approved"}
        keycloak.default_role_composites.add("approved")
        keycloak.default_groups.append(group_id)

        realm.handler({"action": "initialize"}, None)

        assert keycloak.group_roles[group_id] == set()
        assert keycloak.default_role_composites == set()
        assert keycloak.default_groups == []


class TestTheAccountsThatExistWhenTheGateArrives:
    def test_accounts_an_operator_vouched_for_are_approved_once_and_others_are_left_as_applications(
        self,
        handler_module,  # noqa: F811
        keycloak,
        config,
    ):
        # A realm without the gate: accounts with and without a verified address.
        admin = idp_init.KeycloakAdmin(config)
        admin.request("POST", "", {**idp_init.realm_settings(config), "registrationAllowed": False})
        for name, verified in (("olduser", True), ("oddone", False)):
            admin.request(
                "POST",
                "/platform/users",
                {"username": name, "email": f"{name}@example.com", "emailVerified": verified, "enabled": True},
            )

        summary = handler_module.handler({"action": "initialize"}, None)

        assert summary["applications"]["gateInstalled"] is True
        assert summary["applications"]["accountsApproved"] == 1
        assert keycloak.approved("olduser") is True
        assert keycloak.approved("oddone") is False
        # The role was given before the flow that asks for it was bound.
        writes = [(method, path) for method, path, _body in keycloak.log if method != "GET"]
        granted = next(i for i, w in enumerate(writes) if w[1].endswith("/role-mappings/realm"))
        bound = next(
            i
            for i, (method, path, body) in enumerate([e for e in keycloak.log if e[0] != "GET"])
            if method == "PUT" and path == "/platform" and "browserFlow" in (body or {})
        )
        assert granted < bound

    def test_a_later_run_does_not_read_a_bare_mark_as_approval(self, realm, keycloak):
        stray = keycloak.register("stray")
        keycloak.users[stray]["emailVerified"] = True  # "verified" with no address vouches for nothing

        summary = realm.handler({"action": "initialize"}, None)

        assert summary["applications"]["accountsApproved"] == 0
        assert summary["applications"]["accountsRepaired"] == []
        assert keycloak.approved("stray") is False
        # Neither an application any more nor an account that may sign in: the operator is told.
        assert [entry["username"] for entry in summary["applications"]["unclassified"]] == ["stray"]


class TestWhetherTheFormIsOpen:
    def test_open_in_a_deployment_with_a_console(self, realm, keycloak):
        assert keycloak.realms["platform"]["registrationAllowed"] is True
        assert keycloak.realms["platform"]["attributes"]["platform.applications.enabled"] == "true"
        # The realm's own attributes are kept: an update replaces the whole map.
        assert keycloak.realms["platform"]["attributes"]["cibaInterval"] == "5"

    def test_closed_without_a_console_because_nobody_could_approve(self, handler_module, keycloak):  # noqa: F811
        summary = handler_module.handler({"action": "initialize"}, None)
        assert summary["applications"]["open"] is False
        assert summary["applications"]["reason"] == "no console"
        assert keycloak.realms["platform"]["registrationAllowed"] is False

    def test_it_closes_at_the_limit_and_opens_again_below_it(self, realm, keycloak, monkeypatch):
        monkeypatch.setenv("IDP_APPLICATION_LIMIT", "2")
        first = keycloak.register("zhangsan")
        keycloak.register("lisi")

        listed = realm.applications_handler({"action": "list-applications"}, None)
        assert listed["registration"] == {"open": False, "reason": "limit reached", "pending": 2, "limit": 2}
        assert keycloak.realms["platform"]["registrationAllowed"] is False

        result = realm.applications_handler({"action": "reject-application", "id": first, "username": "zhangsan"}, None)
        assert result["registration"]["open"] is True
        assert keycloak.realms["platform"]["registrationAllowed"] is True

    def test_a_deployment_run_keeps_it_closed_at_the_limit(self, realm, keycloak, monkeypatch):
        monkeypatch.setenv("IDP_APPLICATION_LIMIT", "1")
        keycloak.register("zhangsan")
        summary = realm.handler({"action": "initialize"}, None)
        assert summary["applications"]["open"] is False
        assert keycloak.realms["platform"]["registrationAllowed"] is False

    def test_an_operator_closes_it_until_an_operator_opens_it(self, realm, keycloak):
        closed = realm.handler({"action": "set-applications", "open": False}, None)
        assert closed["registration"]["reason"] == "closed by an operator"
        assert keycloak.realms["platform"]["registrationAllowed"] is False
        # Neither a deployment nor a sweep opens it behind the operator's back.
        assert realm.handler({"action": "initialize"}, None)["applications"]["open"] is False
        assert realm.applications_handler({"action": "sweep-applications"}, None)["registration"]["open"] is False

        opened = realm.handler({"action": "set-applications", "open": True}, None)
        assert opened["registration"]["open"] is True

    @pytest.mark.parametrize("event", [{"open": "yes"}, {}, {"open": True, "limit": 5}])
    def test_the_switch_takes_true_or_false_and_nothing_else(self, realm, event):
        with pytest.raises(ValueError):
            realm.handler({"action": "set-applications", **event}, None)

    def test_the_console_cannot_use_the_switch(self, realm):
        with pytest.raises(ValueError, match="administration function"):
            realm.applications_handler({"action": "set-applications", "open": False}, None)


class TestAnOperatorNeverTakesAnApplicationOver:
    def test_add_user_refuses_a_login_name_an_application_holds(self, realm, keycloak, secrets_manager):  # noqa: F811
        applicant = keycloak.register("zhangsan")
        before = json.dumps(keycloak.users[applicant], sort_keys=True)
        keycloak.log.clear()
        stored = dict(secrets_manager.values)

        with pytest.raises(ValueError, match="never approved"):
            realm.handler(
                {"action": "add-user", "username": "zhangsan", "email": "zhangsan@corp.example", "groups": ["Admin"]},
                None,
            )

        # Nothing about the applicant's account changed: not its address, its groups, its role or its password.
        assert json.dumps(keycloak.users[applicant], sort_keys=True) == before
        assert keycloak.writes() == []
        assert keycloak.approved("zhangsan") is False
        assert keycloak.memberships[applicant] == set()
        # And no temporary password was stored for an account that was not opened.
        assert secrets_manager.values == stored

    def test_reset_password_is_refused_for_it_as_well(self, realm, keycloak):
        applicant = keycloak.register("zhangsan")
        held = dict(keycloak.passwords[applicant])
        with pytest.raises(ValueError, match="never approved"):
            realm.handler({"action": "add-user", "username": "zhangsan", "resetPassword": True}, None)
        assert keycloak.passwords[applicant] == held

    def test_the_deployment_does_not_make_an_application_the_first_administrator(self, realm, keycloak, monkeypatch):
        keycloak.register("newboss")
        monkeypatch.setenv("IDP_ADMIN_USERNAME", "newboss")
        monkeypatch.delenv("IDP_ADMIN_EMAIL")
        with pytest.raises(ValueError, match="never approved"):
            realm.handler({"action": "initialize"}, None)
        assert keycloak.approved("newboss") is False
        assert keycloak.memberships[_user(keycloak, "newboss")["id"]] == set()

    def test_an_account_an_operator_opens_may_sign_in_once_its_password_is_set(self, realm, keycloak):
        keycloak.log.clear()
        realm.handler({"action": "add-user", "username": "lisi"}, None)
        assert keycloak.approved("lisi") is True
        writes = [path.rsplit("/", 1)[-1] if "users/" in path else path for _m, path in keycloak.writes()]
        assert writes.index("reset-password") < writes.index("realm")  # .../role-mappings/realm

    def test_get_user_says_that_an_application_is_not_approved(self, realm, keycloak):
        keycloak.register("zhangsan")
        answer = realm.handler({"action": "get-user", "username": "zhangsan"}, None)
        assert answer["exists"] is True
        assert answer["approved"] is False


class TestListing:
    def test_it_lists_what_the_administrator_decides_on(self, realm, keycloak):
        second = keycloak.register("lisi", "li.si@example.com", created_ms=1_800_000_100_000)
        first = keycloak.register("zhangsan", "zhang.san@example.com", created_ms=1_800_000_000_000)

        listed = realm.applications_handler({"action": "list-applications"}, None)

        assert listed["applications"] == [
            {
                "id": first,
                "username": "zhangsan",
                "contactEmail": "zhang.san@example.com",
                "email": "zhangsan@platform.invalid",
                "appliedAt": "2027-01-15T08:00:00Z",
                "source": "203.0.113.9",
                "problem": None,
            },
            {
                "id": second,
                "username": "lisi",
                "contactEmail": "li.si@example.com",
                "email": "lisi@platform.invalid",
                "appliedAt": "2027-01-15T08:01:40Z",
                "source": "203.0.113.9",
                "problem": None,
            },
        ]
        assert listed["registration"]["open"] is True
        assert listed["groups"] == ["launchpad-users"]

    def test_accounts_that_may_sign_in_and_service_accounts_are_not_applications(self, realm, keycloak):
        keycloak.register("service-account-coa-mcp-service-launchpad")
        listed = realm.applications_handler({"action": "list-applications"}, None)
        assert listed["applications"] == []

    def test_every_page_of_accounts_is_read(self, realm, keycloak, monkeypatch):
        monkeypatch.setattr(registration, "_PAGE", 2)
        names = [f"applicant{i}" for i in range(5)]
        for name in names:
            keycloak.register(name)
        for name in ("lisi", "wangwu", "zhaoliu"):
            realm.handler({"action": "add-user", "username": name}, None)

        listed = realm.applications_handler({"action": "list-applications"}, None)

        assert sorted(item["username"] for item in listed["applications"]) == names

    def test_a_name_the_form_should_have_refused_is_listed_as_one_that_can_only_be_rejected(self, realm, keycloak):
        keycloak.register("local-admin")
        keycloak.register("someone@example.com")
        listed = realm.applications_handler({"action": "list-applications"}, None)
        assert [item["problem"] is not None for item in listed["applications"]] == [True, True]

    def test_the_source_is_unknown_when_the_realm_no_longer_has_the_event(self, realm, keycloak):
        keycloak.register("zhangsan")
        keycloak.events.clear()
        listed = realm.applications_handler({"action": "list-applications"}, None)
        assert listed["applications"][0]["source"] is None

    def test_the_log_says_how_many_and_not_who(self, realm, keycloak, caplog):
        keycloak.register("zhangsan", "zhang.san@example.com")
        with caplog.at_level(logging.INFO):
            realm.applications_handler({"action": "list-applications"}, None)
        line = json.loads(caplog.records[-1].getMessage())
        assert line["event"] == "idp_list-applications"
        assert line["count"] == 1
        assert "zhang" not in caplog.text


class TestApproving:
    def test_the_applicant_may_sign_in_under_an_address_of_the_account_s_own(self, realm, keycloak, caplog):
        applicant = keycloak.register("zhangsan", "zhang.san@corp.example")
        keycloak.users[applicant]["requiredActions"] = ["VERIFY_EMAIL"]
        keycloak.log.clear()

        with caplog.at_level(logging.INFO):
            result = realm.applications_handler(
                {
                    "action": "approve-application",
                    "id": applicant,
                    "username": "zhangsan",
                    "groups": ["launchpad-users"],
                    "by": "local-admin",
                },
                None,
            )

        assert result["approved"] is True
        assert result["email"] == "zhangsan@platform.invalid"
        user = keycloak.users[applicant]
        # What the applicant typed is still only a contact detail: it never became the principal.
        assert user["email"] == "zhangsan@platform.invalid"
        assert user["emailVerified"] is True
        assert user["requiredActions"] == []
        assert user["attributes"]["contactEmail"] == ["zhang.san@corp.example"]
        assert keycloak.group_names_of("zhangsan@platform.invalid") == ["launchpad-users"]
        assert keycloak.approved("zhangsan") is True
        # The role is the last thing the account is given, after its address and after every group:
        # until then it still cannot sign in.
        writes = [path for method, path in keycloak.writes() if "/users/" in path]
        assert writes[-1].endswith("/role-mappings/realm")
        role_at = next(i for i, path in enumerate(writes) if path.endswith("/role-mappings/realm"))
        address_at = writes.index(f"/platform/users/{applicant}")
        group_at = max(i for i, path in enumerate(writes) if "/groups/" in path)
        assert address_at < role_at and group_at < role_at
        assert [path for path in writes if path.endswith("/role-mappings/realm")] == [writes[role_at]]
        # The log names the account and who decided, and not the address the applicant typed.
        line = json.loads(caplog.records[-1].getMessage())
        assert (line["event"], line["username"], line["by"]) == ("idp_approve-application", "zhangsan", "local-admin")
        assert "corp.example" not in caplog.text
        # The password is the applicant's own: nothing set it, nothing stored it.
        assert not any(path.endswith("/reset-password") for _m, path in keycloak.writes())

    def test_an_approval_that_stops_before_its_last_step_lets_nobody_in(self, realm, keycloak, monkeypatch):
        applicant = keycloak.register("zhangsan")

        def stop(*_args, **_kwargs):
            raise idp_init.IdpError("the provider went away", 503)

        event = {
            "action": "approve-application",
            "id": applicant,
            "username": "zhangsan",
            "groups": ["launchpad-users"],
        }
        with monkeypatch.context() as patched:
            patched.setattr(idp_init, "ensure_group", stop)
            with pytest.raises(idp_init.IdpError):
                realm.applications_handler(event, None)
        # It has its address by now and is in no list of applications any more - and it holds no role.
        assert keycloak.users[applicant]["email"] == "zhangsan@platform.invalid"
        assert keycloak.approved("zhangsan") is False
        listed = realm.applications_handler({"action": "list-applications"}, None)
        assert listed["applications"] == []
        assert [entry["username"] for entry in listed["unclassified"]] == ["zhangsan"]
        # The operator finishes it (or the next run of the initializer does): the password stays the applicant's.
        realm.handler({"action": "add-user", "username": "zhangsan", "groups": ["launchpad-users"]}, None)
        assert keycloak.approved("zhangsan") is True
        assert keycloak.group_names_of("zhangsan@platform.invalid") == ["launchpad-users"]

    def test_a_disabled_application_is_not_approved(self, realm, keycloak):
        applicant = keycloak.register("zhangsan")
        keycloak.users[applicant]["enabled"] = False
        keycloak.log.clear()
        with pytest.raises(ValueError, match="'zhangsan' is disabled; reject it"):
            realm.applications_handler({"action": "approve-application", "id": applicant, "username": "zhangsan"}, None)
        assert keycloak.writes() == []
        assert keycloak.approved("zhangsan") is False

    def test_an_applicant_disabled_while_the_approval_runs_is_not_switched_on_by_it(self, realm, keycloak, monkeypatch):
        """The approval read the account while it was enabled; what it writes must not send that back."""
        applicant = keycloak.register("zhangsan")
        real = registration.gate_problem

        def disabled_meanwhile(admin, realm_name):
            keycloak.users[applicant]["enabled"] = False  # disable-user, between the read and the write
            return real(admin, realm_name)

        monkeypatch.setattr(registration, "gate_problem", disabled_meanwhile)
        keycloak.log.clear()
        realm.applications_handler({"action": "approve-application", "id": applicant, "username": "zhangsan"}, None)

        assert keycloak.users[applicant]["enabled"] is False
        assert [path for method, path, body in keycloak.log if "/users/" in path and "enabled" in (body or {})] == []

    def test_without_groups_the_account_joins_none(self, realm, keycloak):
        applicant = keycloak.register("zhangsan")
        realm.applications_handler({"action": "approve-application", "id": applicant, "username": "zhangsan"}, None)
        assert keycloak.memberships[applicant] == set()
        assert keycloak.approved("zhangsan") is True

    @pytest.mark.parametrize("groups", [["Admin"], ["launchpad-users", "Admin"], ["Analysts"], "launchpad-users"])
    def test_a_group_that_is_not_on_the_deployment_s_list_is_refused_before_anything_changes(
        self, realm, keycloak, groups
    ):
        applicant = keycloak.register("zhangsan")
        keycloak.log.clear()
        with pytest.raises(ValueError):
            realm.applications_handler(
                {"action": "approve-application", "id": applicant, "username": "zhangsan", "groups": groups}, None
            )
        assert keycloak.writes() == []
        assert keycloak.approved("zhangsan") is False

    def test_the_administrators_group_cannot_be_put_on_the_list(self, realm, monkeypatch):
        monkeypatch.setenv("IDP_APPLICATION_GROUPS", "launchpad-users,Admin")
        with pytest.raises(ValueError, match="Admin"):
            realm.applications_handler({"action": "list-applications"}, None)

    def test_an_account_that_may_already_sign_in_is_not_touched(self, realm, keycloak):
        analyst = _user(keycloak, "analyst")
        keycloak.log.clear()
        for action in ("approve-application", "reject-application"):
            with pytest.raises(ValueError, match="not an application"):
                realm.applications_handler({"action": action, "id": analyst["id"], "username": "analyst"}, None)
        assert keycloak.writes() == []
        assert analyst["id"] in keycloak.users

    def test_a_service_account_is_not_touched(self, realm, keycloak):
        robot = keycloak.register("service-account-coa-mcp-service-launchpad")
        for action in ("approve-application", "reject-application"):
            with pytest.raises(ValueError, match="service account"):
                realm.applications_handler(
                    {"action": action, "id": robot, "username": "service-account-coa-mcp-service-launchpad"}, None
                )
        assert robot in keycloak.users

    def test_the_id_and_the_login_name_must_name_the_same_account(self, realm, keycloak):
        applicant = keycloak.register("zhangsan")
        keycloak.register("lisi")
        with pytest.raises(ValueError, match="same account"):
            realm.applications_handler({"action": "approve-application", "id": applicant, "username": "lisi"}, None)
        assert keycloak.approved("zhangsan") is False
        assert keycloak.approved("lisi") is False

    @pytest.mark.parametrize("name", ["local-admin", "admin2@example.com", "Zhang San", "service-account-x"])
    def test_a_login_name_outside_the_rule_is_never_approved(self, realm, keycloak, name):
        applicant = keycloak.register(name)
        with pytest.raises(ValueError):
            realm.applications_handler({"action": "approve-application", "id": applicant, "username": name}, None)
        assert "approved" not in keycloak.user_roles.get(applicant, set())

    def test_an_application_without_a_password_is_not_approved(self, realm, keycloak):
        applicant = keycloak.register("zhangsan", password=False)
        with pytest.raises(ValueError, match="no password"):
            realm.applications_handler({"action": "approve-application", "id": applicant, "username": "zhangsan"}, None)
        assert keycloak.approved("zhangsan") is False

    def test_an_address_another_account_holds_is_not_given_twice(self, realm, keycloak, config):
        admin = idp_init.KeycloakAdmin(config)
        admin.request(
            "POST",
            "/platform/users",
            {"username": "other", "email": "zhangsan@platform.invalid", "emailVerified": True, "enabled": True},
        )
        applicant = keycloak.register("zhangsan")
        with pytest.raises(ValueError, match="another account"):
            realm.applications_handler({"action": "approve-application", "id": applicant, "username": "zhangsan"}, None)
        assert keycloak.approved("zhangsan") is False

    def test_an_application_that_is_gone_is_said_to_be_gone(self, realm):
        result = realm.applications_handler(
            {"action": "approve-application", "id": "0b9c6a2e-0000-4000-8000-000000000000", "username": "ghost"}, None
        )
        assert (result["found"], result["approved"]) == (False, False)

    @pytest.mark.parametrize(
        "event",
        [
            {"id": "../users", "username": "zhangsan"},
            {"id": "", "username": "zhangsan"},
            {"username": "zhangsan"},
            {"id": "abc"},
            {"id": "abc", "username": "zhangsan", "email": "zhangsan@corp.example"},
            {"id": "abc", "username": "zhangsan", "by": "x" * 65},
        ],
    )
    def test_a_malformed_request_is_refused(self, realm, keycloak, event):
        keycloak.register("zhangsan")
        keycloak.log.clear()
        with pytest.raises(ValueError):
            realm.applications_handler({"action": "approve-application", **event}, None)
        assert keycloak.writes() == []


class TestRejecting:
    def test_the_account_is_deleted_and_the_login_name_is_free_again(self, realm, keycloak):
        applicant = keycloak.register("zhangsan")
        result = realm.applications_handler(
            {"action": "reject-application", "id": applicant, "username": "zhangsan", "by": "admin"}, None
        )
        assert result["rejected"] is True
        assert applicant not in keycloak.users
        # An operator may now open the name; so may another applicant.
        realm.handler({"action": "add-user", "username": "zhangsan"}, None)
        assert keycloak.approved("zhangsan") is True

    def test_rejecting_twice_changes_nothing_the_second_time(self, realm, keycloak):
        applicant = keycloak.register("zhangsan")
        event = {"action": "reject-application", "id": applicant, "username": "zhangsan"}
        realm.applications_handler(event, None)
        keycloak.log.clear()
        assert realm.applications_handler(event, None)["found"] is False
        assert keycloak.writes() == []


class TestSweeping:
    NOW = 1_800_000_000 + 30 * 86400

    def _sweep(self, config, **settings):
        admin = idp_init.KeycloakAdmin(config)
        return applications.sweep_applications(admin, applications.Settings(**settings), now=self.NOW)

    def test_an_application_nobody_decided_in_time_is_deleted(self, realm, keycloak, config):
        now_ms = self.NOW * 1000
        old = keycloak.register("old", created_ms=now_ms - 15 * DAY_MS)
        fresh = keycloak.register("fresh", created_ms=now_ms - 13 * DAY_MS)

        result = self._sweep(config)

        assert result["expired"] == 1
        assert old not in keycloak.users
        assert fresh in keycloak.users

    def test_an_account_that_may_sign_in_is_never_swept_however_old(self, realm, keycloak, config):
        analyst = _user(keycloak, "analyst")
        analyst["createdTimestamp"] = 1
        assert self._sweep(config)["expired"] == 0
        assert analyst["id"] in keycloak.users

    def test_an_application_approved_while_the_sweep_runs_survives(self, realm, keycloak, config, monkeypatch):
        applicant = keycloak.register("zhangsan", created_ms=1)
        listed = registration.unapproved_accounts

        def approve_after_listing(admin, name):
            found = listed(admin, name)
            registration.grant_approved(admin, name, applicant)
            return found

        monkeypatch.setattr(registration, "unapproved_accounts", approve_after_listing)
        result = self._sweep(config)
        assert (result["expired"], result["kept"]) == (0, 1)
        assert applicant in keycloak.users

    def test_sweeping_opens_the_form_once_enough_expired(self, realm, keycloak, config):
        for i in range(3):
            keycloak.register(f"old{i}", created_ms=1)
        registration.apply_registration_switch(idp_init.KeycloakAdmin(config), "platform", limit=3)
        assert keycloak.realms["platform"]["registrationAllowed"] is False

        result = self._sweep(config, limit=3)

        assert result == {
            "expired": 3,
            "due": 3,
            "limit": applications.DEFAULT_SWEEP_LIMIT,
            "kept": 0,
            "remaining": 0,
            "unclassified": 0,
            "registration": {"open": True, "reason": None, "pending": 0, "limit": 3},
        }
        assert keycloak.realms["platform"]["registrationAllowed"] is True


def _strip_role(keycloak, username):
    """The account as it is when its mark is gone: everything an operator gave it, without the role."""
    user = _user(keycloak, username)
    keycloak.user_roles[user["id"]] = set()
    return user


def _lose_the_role(keycloak):
    """The realm after somebody deleted the role and something made an empty one again."""
    keycloak.user_roles.clear()


# Long before any clock these tests run under (the handler's own sweep uses the real one): an
# account created then is past every time allowed.
OLD_MS = 1_600_000_000_000


class TestWhatAnApplicationIs:
    """An application is told by what the account carries; the role being absent says nothing by itself."""

    def _sweep(self, realm, **event):
        return realm.applications_handler({"action": "sweep-applications", **event}, None)

    def test_an_operator_s_account_without_the_role_is_not_an_application(self, realm, keycloak):
        analyst = _strip_role(keycloak, "analyst")
        analyst["createdTimestamp"] = OLD_MS
        applicant = keycloak.register("zhangsan")

        listed = realm.applications_handler({"action": "list-applications"}, None)

        assert [item["username"] for item in listed["applications"]] == ["zhangsan"]
        assert [(entry["username"], entry["id"]) for entry in listed["unclassified"]] == [("analyst", analyst["id"])]
        assert "e-mail address" in listed["unclassified"][0]["why"]
        assert listed["registration"]["pending"] == 1
        assert applicant in keycloak.users

    @pytest.mark.parametrize("action", ["approve-application", "reject-application"])
    def test_it_can_be_neither_approved_nor_rejected(self, realm, keycloak, action):
        analyst = _strip_role(keycloak, "analyst")
        before = json.dumps(analyst, sort_keys=True)
        keycloak.log.clear()
        with pytest.raises(ValueError, match="not an application: it has an e-mail address"):
            realm.applications_handler({"action": action, "id": analyst["id"], "username": "analyst"}, None)
        assert keycloak.writes() == []
        # In particular an approval did not replace its address by the made-up one.
        assert json.dumps(_user(keycloak, "analyst"), sort_keys=True) == before

    def test_the_sweep_never_deletes_it_however_old(self, realm, keycloak, caplog):
        analyst = _strip_role(keycloak, "analyst")
        analyst["createdTimestamp"] = OLD_MS
        with caplog.at_level(logging.ERROR):
            result = self._sweep(realm)
        assert (result["expired"], result["due"], result["unclassified"]) == (0, 0, 1)
        assert analyst["id"] in keycloak.users
        # Reported where somebody reads it: an account that cannot sign in and that nothing will decide.
        attention = [json.loads(r.message) for r in caplog.records if "idp_applications_attention" in r.message]
        assert len(attention) == 1 and "add-user" in attention[0]["detail"]

    @pytest.mark.parametrize(
        ("change", "why"),
        [
            (lambda user: user.update(email="zhangsan@corp.example"), "e-mail address"),
            (lambda user: user.update(emailVerified=True), "e-mail address"),
            (lambda user: user.update(attributes={}), "no contact address"),
            (lambda user: user.update(attributes={"contactEmail": ["  "]}), "no contact address"),
            (lambda user: user.update(serviceAccountClientId="some-client"), None),
        ],
    )
    def test_each_thing_the_page_leaves_is_required(self, realm, keycloak, change, why):
        applicant = keycloak.register("zhangsan", created_ms=OLD_MS)
        change(keycloak.users[applicant])

        listed = realm.applications_handler({"action": "list-applications"}, None)
        assert listed["applications"] == []
        # A service account is nobody's to look at; every other one is named with the reason.
        assert [entry["why"].count(why) for entry in listed["unclassified"]] == ([1] if why else [])
        with pytest.raises(ValueError, match="not an application"):
            realm.applications_handler({"action": "reject-application", "id": applicant, "username": "zhangsan"}, None)
        assert self._sweep(realm)["expired"] == 0
        assert applicant in keycloak.users

    def test_an_account_in_a_group_is_not_an_application(self, realm, keycloak):
        applicant = keycloak.register("zhangsan", created_ms=OLD_MS)
        group_id = next(i for i, g in keycloak.groups.items() if g["name"] == "Admin")
        keycloak.memberships[applicant].add(group_id)

        listed = realm.applications_handler({"action": "list-applications"}, None)
        assert listed["applications"] == []
        assert "in a group (Admin)" in listed["unclassified"][0]["why"]
        for action in ("approve-application", "reject-application"):
            with pytest.raises(ValueError, match="in a group"):
                realm.applications_handler({"action": action, "id": applicant, "username": "zhangsan"}, None)
        assert self._sweep(realm)["expired"] == 0
        assert applicant in keycloak.users

    def test_the_operator_gives_an_account_with_an_address_its_role_back(self, realm, keycloak, secrets_manager):  # noqa: F811
        analyst = _strip_role(keycloak, "analyst")
        held = dict(keycloak.passwords[analyst["id"]])
        stored = dict(secrets_manager.values)

        answer = realm.handler({"action": "add-user", "username": "analyst"}, None)

        assert answer["created"] is False and answer["email"] == "analyst@example.com"
        assert keycloak.approved("analyst") is True
        # Its password is the one it had: nothing was reset, nothing new was stored.
        assert keycloak.passwords[analyst["id"]] == held
        assert secrets_manager.values == stored


class TestTheMarkGoesMissing:
    """The role is not there (yet, or any more) and real accounts must survive."""

    def _realm_without_the_gate(self, config, keycloak):
        """A realm without the gate, with two accounts an operator opened a month ago."""
        admin = idp_init.KeycloakAdmin(config)
        admin.request("POST", "", {**idp_init.realm_settings(config), "registrationAllowed": False})
        for name in ("olduser", "olderuser"):
            admin.request(
                "POST",
                "/platform/users",
                {"username": name, "email": f"{name}@example.com", "emailVerified": True, "enabled": True},
            )
            _user(keycloak, name)["createdTimestamp"] = OLD_MS
        return admin

    def test_a_sweep_between_creating_the_role_and_handing_it_out_deletes_nobody(
        self,
        handler_module,  # noqa: F811
        keycloak,
        config,
    ):
        admin = self._realm_without_the_gate(config, keycloak)
        # The first step of the run that installs the gate; the schedule fires before the next one.
        registration.ensure_approved_role(admin, "platform")
        keycloak.log.clear()

        result = handler_module.applications_handler({"action": "sweep-applications"}, None)

        # The role is there and the sign-in flow is not the gate's: nothing is deleted, and the page
        # (closed already, on a realm without the gate) is said to be closed for that reason.
        assert (result["expired"], result["skipped"]) == (0, "gate changed")
        assert result["registration"]["open"] is False and "sign-in flow" in result["registration"]["problem"]
        assert set(result) == {"expired", "skipped", "registration"}
        assert sorted(u["username"] for u in keycloak.users.values()) == ["olderuser", "olduser"]
        assert keycloak.writes() == []
        # And the run goes on to hand the role out.
        summary = handler_module.handler({"action": "initialize"}, None)
        assert summary["applications"]["accountsApproved"] == 2
        assert keycloak.approved("olduser") and keycloak.approved("olderuser")

    def test_nothing_is_listed_or_decided_before_the_gate_is_in_place(self, handler_module, keycloak, config):  # noqa: F811
        admin = self._realm_without_the_gate(config, keycloak)
        registration.ensure_approved_role(admin, "platform")
        # Even an account that looks exactly like an application: the page was not ours yet.
        applicant = keycloak.register("zhangsan", created_ms=OLD_MS)
        keycloak.log.clear()

        listed = handler_module.applications_handler({"action": "list-applications"}, None)
        assert listed["applications"] == [] and listed["unclassified"] == []
        assert (listed["registration"]["open"], listed["registration"]["reason"]) == (False, "gate changed")
        for action in ("approve-application", "reject-application"):
            with pytest.raises(ValueError, match="run the initializer first"):
                handler_module.applications_handler({"action": action, "id": applicant, "username": "zhangsan"}, None)
        assert handler_module.applications_handler({"action": "sweep-applications"}, None)["expired"] == 0
        assert keycloak.writes() == []
        assert applicant in keycloak.users

    def test_a_realm_the_initializer_never_touched_is_left_alone_and_nothing_is_reported(
        self,
        handler_module,  # noqa: F811
        keycloak,
        config,
        caplog,
    ):
        # No role, none of the gate's flows, and no registrations taken: not "the gate was taken away"
        # but "it was never here".
        self._realm_without_the_gate(config, keycloak)
        applicant = keycloak.register("zhangsan", created_ms=OLD_MS)
        assert keycloak.realms["platform"]["registrationAllowed"] is False
        keycloak.log.clear()

        with caplog.at_level(logging.ERROR):
            swept = handler_module.applications_handler({"action": "sweep-applications"}, None)
        listed = handler_module.applications_handler({"action": "list-applications"}, None)

        quiet = {"open": False, "reason": "not installed", "pending": 0, "limit": 100}
        assert swept == {"expired": 0, "skipped": "not installed", "registration": quiet}
        assert listed["applications"] == [] and listed["registration"] == quiet
        with pytest.raises(ValueError, match="run the initializer first"):
            handler_module.applications_handler(
                {"action": "reject-application", "id": applicant, "username": "zhangsan"}, None
            )
        assert keycloak.writes() == []
        assert not [r for r in caplog.records if "idp_applications_attention" in r.message]
        assert applicant in keycloak.users

    def _attention(self, caplog):
        return [json.loads(r.message) for r in caplog.records if "idp_applications_attention" in r.message]

    def test_a_realm_without_the_gate_that_takes_registrations_has_its_page_closed_and_it_is_said(
        self,
        handler_module,  # noqa: F811
        keycloak,
        config,
        caplog,
    ):
        """Never installed, yet the page is open: whoever registers there is signed in at once."""
        self._realm_without_the_gate(config, keycloak)
        applicant = keycloak.register("zhangsan", created_ms=OLD_MS)
        keycloak.realms["platform"]["registrationAllowed"] = True
        keycloak.log.clear()

        with caplog.at_level(logging.ERROR):
            swept = handler_module.applications_handler({"action": "sweep-applications"}, None)

        assert (swept["expired"], swept["skipped"]) == (0, "gate changed")
        assert swept["registration"]["open"] is False
        assert (
            "took registrations although nothing in it holds an unapproved account back"
            in (swept["registration"]["problem"])
        )
        # The one write: the page is closed. Nothing is deleted, nobody is given anything.
        assert keycloak.writes() == [("PUT", "/platform")]
        assert keycloak.realms["platform"]["registrationAllowed"] is False
        assert applicant in keycloak.users
        (attention,) = self._attention(caplog)
        assert "registration page was closed" in attention["detail"] and "no approved role" in attention["detail"]

        # Said once: with the page closed it is a realm that was never touched, and that is quiet.
        caplog.clear()
        keycloak.log.clear()
        with caplog.at_level(logging.ERROR):
            again = handler_module.applications_handler({"action": "sweep-applications"}, None)
        assert again["skipped"] == "not installed"
        assert keycloak.writes() == [] and self._attention(caplog) == []

    @pytest.mark.parametrize("action", ["list-applications", "approve-application", "reject-application"])
    def test_every_action_closes_that_page_and_decides_nothing(self, handler_module, keycloak, config, action):  # noqa: F811
        self._realm_without_the_gate(config, keycloak)
        applicant = keycloak.register("zhangsan", created_ms=OLD_MS)
        keycloak.realms["platform"]["registrationAllowed"] = True
        event = (
            {"action": action}
            if action == "list-applications"
            else {"action": action, "id": applicant, "username": "zhangsan"}
        )

        if action == "list-applications":
            listed = handler_module.applications_handler(event, None)
            assert listed["applications"] == [] and listed["registration"]["reason"] == "gate changed"
        else:
            with pytest.raises(ValueError, match="nothing is decided now"):
                handler_module.applications_handler(event, None)

        assert keycloak.realms["platform"]["registrationAllowed"] is False
        assert applicant in keycloak.users and keycloak.approved("zhangsan") is False

    def test_a_realm_from_which_every_trace_of_the_gate_was_removed_is_found_by_its_open_page(
        self, realm, keycloak, config, caplog
    ):
        """The role deleted, the sign-in and the registration flow bound
        back to Keycloak's own, the gate's flows deleted. It cannot be told from a realm the initializer
        never saw - except that it takes registrations."""
        applicant = keycloak.register("zhangsan", created_ms=OLD_MS)
        assert keycloak.realms["platform"]["registrationAllowed"] is True
        keycloak.roles.pop("approved")
        keycloak.user_roles.clear()
        keycloak.realms["platform"].update(browserFlow="browser", registrationFlow="registration")
        for alias in [a for a in keycloak.flows if a.startswith("platform-")]:
            keycloak._drop_flow(alias)  # noqa: SLF001 - the fake's own
        assert registration.gate_was_installed(idp_init.KeycloakAdmin(config), "platform") is False

        with caplog.at_level(logging.ERROR):
            swept = realm.applications_handler({"action": "sweep-applications"}, None)

        assert (swept["expired"], swept["skipped"]) == (0, "gate changed")
        assert keycloak.realms["platform"]["registrationAllowed"] is False
        assert len(self._attention(caplog)) == 1
        assert applicant in keycloak.users and len(keycloak.users) >= 3  # nobody was deleted
        # The next run of the initializer puts everything back: the gate, the marks, the open page.
        summary = realm.handler({"action": "initialize"}, None)
        assert summary["applications"]["gateInstalled"] is True and summary["applications"]["open"] is True
        assert keycloak.approved("analyst") is True and keycloak.approved("zhangsan") is False

    def test_with_the_role_lost_no_account_is_listed_rejected_or_swept(self, realm, keycloak, monkeypatch):
        monkeypatch.setenv("IDP_APPLICATION_TTL_DAYS", "14")
        for user in keycloak.users.values():
            user["createdTimestamp"] = OLD_MS
        names = sorted(u["username"] for u in keycloak.users.values() if not u.get("serviceAccountClientId"))
        _lose_the_role(keycloak)

        listed = realm.applications_handler({"action": "list-applications"}, None)
        assert listed["applications"] == []
        assert sorted(entry["username"] for entry in listed["unclassified"]) == names
        first_admin = _user(keycloak, names[0])
        for user in (first_admin, _user(keycloak, "analyst")):
            with pytest.raises(ValueError, match="not an application"):
                realm.applications_handler(
                    {"action": "reject-application", "id": user["id"], "username": user["username"]}, None
                )
        result = realm.applications_handler({"action": "sweep-applications"}, None)
        assert result["expired"] == 0
        assert sorted(u["username"] for u in keycloak.users.values() if not u.get("serviceAccountClientId")) == names

    def test_the_next_run_hands_the_role_back_and_names_who_got_it(self, realm, keycloak):
        applicant = keycloak.register("zhangsan")
        _lose_the_role(keycloak)

        summary = realm.handler({"action": "initialize"}, None)

        repaired = summary["applications"]["accountsRepaired"]
        assert "analyst" in repaired and len(repaired) == 2  # the first administrator and the analyst
        assert summary["applications"]["accountsApproved"] == 2
        assert summary["applications"]["gateInstalled"] is False
        assert keycloak.approved("analyst") is True
        # An application is still one: the run gave it nothing.
        assert keycloak.approved("zhangsan") is False
        assert applicant in keycloak.users
        assert summary["applications"]["unclassified"] == []

    def test_a_verified_account_without_a_role_made_while_the_gate_was_in_place_is_kept_and_repaired(
        self, realm, keycloak, config
    ):
        # An account with a verified address and no role, as an add-user that gives no role leaves one.
        admin = idp_init.KeycloakAdmin(config)
        admin.request(
            "POST",
            "/platform/users",
            {"username": "rollback", "email": "rollback@example.com", "emailVerified": True, "enabled": True},
        )
        account = _user(keycloak, "rollback")
        account["createdTimestamp"] = OLD_MS

        assert realm.applications_handler({"action": "sweep-applications"}, None)["expired"] == 0
        assert account["id"] in keycloak.users
        summary = realm.handler({"action": "initialize"}, None)
        assert summary["applications"]["accountsRepaired"] == ["rollback"]
        assert keycloak.approved("rollback") is True


class TestAGateThatIsNotIntact:
    """Between two runs of the initializer somebody changes the realm: the registration page must not stay open."""

    def _admin(self, config):
        return idp_init.KeycloakAdmin(config)

    def test_an_intact_gate_has_no_problem(self, realm, config):
        assert registration.gate_problem(self._admin(config), "platform") is None

    @pytest.mark.parametrize(
        ("change", "problem"),
        [
            (lambda k: k.roles.pop("approved"), "has no 'approved' role"),
            (lambda k: k.realms["platform"].update(browserFlow="browser"), "sign-in flow is 'browser'"),
            (lambda k: k.realms["platform"].update(registrationFlow="registration"), "registration flow is"),
            (
                lambda k: next(
                    e for e in k.executions["platform-browser"] if e["displayName"] == "platform-browser-gate"
                ).update(requirement="DISABLED"),
                "sign-in flow 'platform-browser' does not have the steps",
            ),
            (
                lambda k: next(
                    e for e in k.executions["platform-browser"] if e["displayName"] == "platform-browser-address"
                ).update(requirement="DISABLED"),
                "sign-in flow 'platform-browser' does not have the steps",
            ),
            (
                lambda k: next(c for c in k.flow_configs.values() if c["config"].get("attribute_name") == "email")[
                    "config"
                ].update({"not": "false"}),
                "sign-in flow 'platform-browser' does not have the steps",
            ),
            (
                lambda k: k.executions["platform-registration"].pop(),
                "registration flow 'platform-registration' does not have the steps",
            ),
        ],
    )
    def test_each_change_is_found_and_closes_the_page_at_the_next_scheduled_run(
        self, realm, keycloak, config, caplog, change, problem
    ):
        assert keycloak.realms["platform"]["registrationAllowed"] is True
        change(keycloak)
        assert problem in registration.gate_problem(self._admin(config), "platform")

        applicant = keycloak.register("zhangsan", created_ms=OLD_MS)
        unbound = keycloak.realms["platform"]["browserFlow"] not in registration.BROWSER_FLOWS
        with caplog.at_level(logging.ERROR):
            result = realm.applications_handler({"action": "sweep-applications"}, None)

        if unbound:
            # The realm bound back to a flow that is not the gate's: every application can sign in, and
            # "without the role" means nothing - so nothing is deleted, but the page is closed and it is said.
            assert (result["expired"], result["skipped"]) == (0, "gate changed")
            assert applicant in keycloak.users
            listed = realm.applications_handler({"action": "list-applications"}, None)
            assert listed["applications"] == [] and listed["registration"]["reason"] == "gate changed"
            for action in ("approve-application", "reject-application"):
                with pytest.raises(ValueError, match="nothing is decided now"):
                    realm.applications_handler({"action": action, "id": applicant, "username": "zhangsan"}, None)
            assert applicant in keycloak.users and keycloak.approved("zhangsan") is False
        assert result["registration"]["open"] is False
        assert result["registration"]["reason"] == "gate changed"
        assert problem in result["registration"]["problem"]
        assert keycloak.realms["platform"]["registrationAllowed"] is False
        attention = [json.loads(r.message) for r in caplog.records if "idp_applications_attention" in r.message]
        assert len(attention) == 1 and "registration page was closed" in attention[0]["detail"]

    def test_either_trace_of_the_gate_tells_a_realm_it_was_taken_from(self, realm, keycloak, config):
        """The role deleted *and* the realm bound to Keycloak's own flow: the gate's flows are still there."""
        admin = self._admin(config)
        keycloak.realms["platform"].update(browserFlow="browser")
        keycloak.roles.pop("approved")
        keycloak.user_roles.clear()
        assert registration.gate_was_installed(admin, "platform") is True

        result = realm.applications_handler({"action": "sweep-applications"}, None)

        assert result["skipped"] == "gate changed"
        assert keycloak.realms["platform"]["registrationAllowed"] is False
        # With the flows gone as well there is nothing left to tell it by.
        for alias in [a for a in keycloak.flows if a.startswith("platform-")]:
            keycloak._drop_flow(alias)  # noqa: SLF001 - the fake's own
        assert registration.gate_was_installed(admin, "platform") is False

    def test_nobody_is_approved_while_the_gate_is_not_intact(self, realm, keycloak):
        applicant = keycloak.register("zhangsan")
        keycloak.roles.pop("approved")
        keycloak.user_roles.clear()
        keycloak.log.clear()

        with pytest.raises(ValueError, match="no application is approved now: the realm has no 'approved' role"):
            realm.applications_handler({"action": "approve-application", "id": applicant, "username": "zhangsan"}, None)
        assert keycloak.writes() == []
        # Listing still works (nobody holds a role that is not there) and says the page is closed and why.
        listed = realm.applications_handler({"action": "list-applications"}, None)
        assert [item["username"] for item in listed["applications"]] == ["zhangsan"]
        assert listed["registration"]["reason"] == "gate changed"

    def test_the_next_run_of_the_initializer_puts_it_back_and_opens_the_page(self, realm, keycloak, config):
        keycloak.roles.pop("approved")
        keycloak.user_roles.clear()
        realm.applications_handler({"action": "sweep-applications"}, None)
        assert keycloak.realms["platform"]["registrationAllowed"] is False

        summary = realm.handler({"action": "initialize"}, None)

        assert registration.gate_problem(self._admin(config), "platform") is None
        assert summary["applications"]["open"] is True and "problem" not in summary["applications"]
        assert keycloak.approved("analyst") is True


class TestWhatHoldsADeleteBack:
    """Each on its own: one wrong reading of what an application is must not cost a real account."""

    def _reject(self, realm, user_id, username):
        return realm.applications_handler({"action": "reject-application", "id": user_id, "username": username}, None)

    def _sweep(self, realm, **event):
        return realm.applications_handler({"action": "sweep-applications", **event}, None)

    def test_the_first_administrator_whatever_the_account_looks_like(self, realm, keycloak, monkeypatch):
        boss = keycloak.register("boss", created_ms=OLD_MS)
        monkeypatch.delenv("IDP_ADMIN_EMAIL")
        monkeypatch.setenv("IDP_ADMIN_USERNAME", "boss")

        with pytest.raises(ValueError, match="first administrator"):
            self._reject(realm, boss, "boss")
        result = self._sweep(realm)
        assert (result["expired"], result["kept"]) == (0, 1)
        assert boss in keycloak.users

    @pytest.mark.parametrize("trace", ["session", "event"])
    def test_an_account_that_ever_finished_signing_in(self, realm, keycloak, trace):
        applicant = keycloak.register("zhangsan", created_ms=OLD_MS)
        if trace == "session":
            keycloak.sessions[applicant] = [{"id": "s1"}]
        else:
            keycloak.events.append({"type": "LOGIN", "userId": applicant, "ipAddress": "203.0.113.9"})
        # Somebody else's sign-in, and this account's failed ones, say nothing about it.
        keycloak.events.append({"type": "LOGIN", "userId": "another", "ipAddress": "203.0.113.9"})
        other = keycloak.register("lisi", created_ms=OLD_MS)
        keycloak.events.append({"type": "LOGIN_ERROR", "userId": other, "ipAddress": "203.0.113.9"})

        with pytest.raises(ValueError, match="signed in before"):
            self._reject(realm, applicant, "zhangsan")
        result = self._sweep(realm)
        assert (result["expired"], result["kept"]) == (1, 1)
        assert applicant in keycloak.users and other not in keycloak.users

    def test_while_nobody_holds_the_role(self, realm, keycloak, caplog):
        applicant = keycloak.register("zhangsan", created_ms=OLD_MS)
        _lose_the_role(keycloak)

        with pytest.raises(ValueError, match="a role that was lost"):
            self._reject(realm, applicant, "zhangsan")
        with caplog.at_level(logging.ERROR):
            result = self._sweep(realm)
        assert result["skipped"] == "nobody holds the approved role" and result["expired"] == 0
        assert applicant in keycloak.users
        assert any("Run the initializer again" in r.message for r in caplog.records)

    @pytest.mark.parametrize("change", ["group", "address"])
    def test_an_account_that_changed_since_the_list_was_read(self, realm, keycloak, config, monkeypatch, change):
        applicant = keycloak.register("zhangsan", created_ms=OLD_MS)
        listed = registration.unapproved_accounts

        def change_after_listing(admin, name):
            found = listed(admin, name)
            if change == "group":
                keycloak.memberships[applicant].add(next(iter(keycloak.groups)))
            else:
                keycloak.users[applicant]["email"] = "zhangsan@corp.example"
            return found

        monkeypatch.setattr(registration, "unapproved_accounts", change_after_listing)
        result = self._sweep(realm)
        assert (result["expired"], result["kept"]) == (0, 1)
        assert applicant in keycloak.users

    def test_one_run_deletes_at_most_the_limit_oldest_first_and_the_next_run_goes_on(
        self, realm, keycloak, monkeypatch, caplog
    ):
        """Many applications that expire at once (made on purpose, three sources in a minute) do not stop
        the clearing: no error, nobody has to act."""
        monkeypatch.setenv("IDP_APPLICATION_SWEEP_LIMIT", "2")
        applicants = [keycloak.register(f"old{i}", created_ms=OLD_MS + i) for i in range(5)]

        with caplog.at_level(logging.INFO):
            first = self._sweep(realm)

        assert {key: first[key] for key in ("expired", "due", "limit", "kept", "remaining")} == {
            "expired": 2,
            "due": 5,
            "limit": 2,
            "kept": 0,
            "remaining": 3,
        }
        assert [applicant in keycloak.users for applicant in applicants] == [False, False, True, True, True]
        assert not [r for r in caplog.records if "idp_applications_attention" in r.message]
        logged = json.loads(next(r.message for r in caplog.records if "idp_sweep-applications" in r.message))
        assert (logged["expired"], logged["remaining"]) == (2, 3)

        second, third, fourth = self._sweep(realm), self._sweep(realm), self._sweep(realm)

        assert [run["expired"] for run in (second, third, fourth)] == [2, 1, 0]
        assert [run.get("remaining") for run in (second, third, fourth)] == [1, 0, None]
        assert not any(applicant in keycloak.users for applicant in applicants)

    def test_accounts_that_are_held_back_do_not_use_up_the_limit(self, realm, keycloak, monkeypatch):
        monkeypatch.setenv("IDP_APPLICATION_SWEEP_LIMIT", "2")
        held = [keycloak.register(f"used{i}", created_ms=OLD_MS + i) for i in range(3)]
        for applicant in held:
            keycloak.sessions[applicant] = [{"id": "s"}]
        late = [keycloak.register(f"old{i}", created_ms=OLD_MS + 10 + i) for i in range(2)]

        result = self._sweep(realm)

        # The three oldest are kept (they signed in); the run still reaches and deletes the two behind them.
        assert (result["expired"], result["kept"], result["remaining"]) == (2, 3, 0)
        assert all(applicant in keycloak.users for applicant in held)
        assert not any(applicant in keycloak.users for applicant in late)

    def test_the_action_may_name_another_limit(self, realm, keycloak, monkeypatch):
        monkeypatch.setenv("IDP_APPLICATION_SWEEP_LIMIT", "2")
        applicants = [keycloak.register(f"old{i}", created_ms=OLD_MS) for i in range(3)]
        result = self._sweep(realm, limit=3)
        assert (result["expired"], result["remaining"]) == (3, 0)
        assert not any(applicant in keycloak.users for applicant in applicants)

    def test_exactly_the_limit_is_ordinary(self, realm, keycloak, monkeypatch):
        monkeypatch.setenv("IDP_APPLICATION_SWEEP_LIMIT", "2")
        for i in range(2):
            keycloak.register(f"old{i}", created_ms=OLD_MS)
        result = self._sweep(realm)
        assert (result["expired"], result["remaining"]) == (2, 0)

    @pytest.mark.parametrize("limit", [0, -1, 10_001, "3", True, 2.5])
    def test_a_limit_that_is_not_a_number_in_range_is_refused(self, realm, keycloak, limit):
        applicant = keycloak.register("old", created_ms=OLD_MS)
        with pytest.raises(ValueError, match='"limit" must be a whole number'):
            self._sweep(realm, limit=limit)
        assert applicant in keycloak.users

    @pytest.mark.parametrize("created", [None, 0, -5, "1700000000000", True])
    def test_an_application_whose_age_is_unknown_is_never_due(self, realm, keycloak, created):
        applicant = keycloak.register("zhangsan")
        keycloak.users[applicant]["createdTimestamp"] = created
        assert self._sweep(realm)["due"] == 0
        assert applicant in keycloak.users

    @pytest.mark.parametrize(
        ("env", "expected"),
        [
            ({}, (applications.DEFAULT_SWEEP_LIMIT, None)),
            ({"IDP_APPLICATION_SWEEP_LIMIT": "50", "IDP_ADMIN_USERNAME": " Admin "}, (50, "admin")),
            ({"IDP_ADMIN_EMAIL": "Boss@Example.com"}, (applications.DEFAULT_SWEEP_LIMIT, "boss@example.com")),
            ({"IDP_ADMIN_USERNAME": "admin", "IDP_ADMIN_EMAIL": "boss@example.com"}, (20, "admin")),
        ],
    )
    def test_the_deployment_names_the_limit_and_the_first_administrator(self, env, expected):
        settings = applications.settings_from_env(env)
        assert (settings.sweep_limit, settings.first_admin) == expected

    @pytest.mark.parametrize("raw", ["0", "many", "10001"])
    def test_a_sweep_limit_out_of_range_is_a_configuration_error(self, raw):
        with pytest.raises(ValueError, match="IDP_APPLICATION_SWEEP_LIMIT"):
            applications.settings_from_env({"IDP_APPLICATION_SWEEP_LIMIT": raw})


class TestWhatTheApplicationsFunctionRefuses:
    @pytest.mark.parametrize(
        "event",
        [
            {"action": "add-user", "username": "x1y"},
            {"action": "delete-user", "username": "analyst"},
            {"action": "disable-user", "username": "analyst"},
            {"action": "get-user", "username": "analyst"},
            {"action": "initialize"},
            {"action": "set-applications", "open": True},
            {"action": "ensure-login-client", "clientId": "x"},
            {"action": "add-service-identity", "name": "x"},
            {},
            {"RequestType": "Create", "action": "list-applications"},
        ],
    )
    def test_every_other_action_before_anything_is_read_or_contacted(self, realm, keycloak, secrets_manager, event):  # noqa: F811
        keycloak.log.clear()
        requests_before = keycloak.token_requests
        with pytest.raises(ValueError, match="administration function"):
            realm.applications_handler(event, None)
        assert keycloak.log == []
        assert keycloak.token_requests == requests_before

    @pytest.mark.parametrize("action", ["list-applications", "sweep-applications"])
    def test_an_unknown_key_is_refused_not_ignored(self, realm, keycloak, action):
        keycloak.log.clear()
        with pytest.raises(ValueError, match="does not take"):
            realm.applications_handler({"action": action, "username": "analyst"}, None)
        assert keycloak.log == []

    def test_the_administration_function_decides_applications_too(self, realm, keycloak):
        applicant = keycloak.register("zhangsan")
        listed = realm.handler({"action": "list-applications"}, None)
        assert [item["username"] for item in listed["applications"]] == ["zhangsan"]
        realm.handler({"action": "approve-application", "id": applicant, "username": "zhangsan"}, None)
        assert keycloak.approved("zhangsan") is True


class TestTheLoginNameRule:
    @pytest.mark.parametrize("name", ["zhangsan", "li.si", "w_w-9", "0day", "a" * 32])
    def test_names_that_can_be_applied_for(self, name):
        assert registration.login_name_problem(name) is None

    @pytest.mark.parametrize(
        "name",
        ["ab", "a" * 33, "Zhang", "zhang san", "-dash", ".dot", "zhang@example.com", "张三", "", None, 7]
        + ["admin", "local-admin", "enduser-smoke", "root", "service-account-x"]
        # a name that contains one of them reads as an authority just the same
        + ["admin2", "sysadmin1", "launchpad-admin", "it-support", "security.team", "x-official", "helpdesk9"],
    )
    def test_names_that_cannot(self, name):
        assert registration.login_name_problem(name) is not None

    def test_an_application_under_a_name_that_reads_as_an_authority_is_never_approved(self, realm, keycloak):
        # (the entry refuses such a name on the form; one that got in some other way can only be rejected)
        applicant = keycloak.register("admin2")
        listed = realm.applications_handler({"action": "list-applications"}, None)
        assert listed["applications"][0]["problem"] == "this login name is reserved"
        with pytest.raises(ValueError, match="cannot be approved"):
            realm.applications_handler({"action": "approve-application", "id": applicant, "username": "admin2"}, None)
        assert keycloak.approved("admin2") is False

    def test_it_is_the_rule_of_an_operator_opened_account(self):
        assert registration.LOGIN_NAME.pattern == idp_init._USERNAME.pattern  # noqa: SLF001

    def test_the_built_in_administrators_and_the_smoke_account_are_reserved(self):
        assert {"admin", "local-admin", "enduser-smoke"} <= registration.RESERVED_LOGIN_NAMES
        assert all(name == name.lower() for name in registration.RESERVED_LOGIN_NAMES)


class TestTheConsoleAdministratorsGroup:
    """Who administers the Launchpad console is a group of the realm, apart from COA's administrators."""

    def test_the_first_administrator_is_in_it_from_the_first_run(self, realm, keycloak):
        admin = next(u for u in keycloak.users.values() if u["username"] == "admin@example.com")
        assert keycloak.group_names_of(admin["email"]) == ["Admin", "launchpad-admins"]

    def test_an_administrator_that_existed_before_the_group_is_added_by_the_run_that_makes_it(
        self,
        handler_module,  # noqa: F811
        keycloak,
        monkeypatch,
    ):
        # A deployment without a console first: the administrator exists, the group does not.
        first = handler_module.handler({"action": "initialize"}, None)
        assert first["consoleAdminGranted"] is False
        assert keycloak.group_names_of("admin@example.com") == ["Admin"]
        monkeypatch.setenv("IDP_LAUNCHPAD_ORIGIN", LAUNCHPAD_ORIGIN)
        monkeypatch.setenv("IDP_LOGIN_SECRET_PREFIX", "coa-dev/idp/login/")

        summary = handler_module.handler({"action": "initialize"}, None)

        assert summary["consoleAdminGroup"] == "launchpad-admins"
        assert summary["consoleAdminGranted"] is True and summary["adminUserCreated"] is False
        assert keycloak.group_names_of("admin@example.com") == ["Admin", "launchpad-admins"]

    def test_an_administrator_made_again_while_the_group_exists_is_put_in(self, realm, keycloak):
        admin = next(u for u in keycloak.users.values() if u["username"] == "admin@example.com")
        realm.handler({"action": "delete-user", "username": "admin@example.com"}, None)
        assert admin["id"] not in keycloak.users

        summary = realm.handler({"action": "initialize"}, None)

        # The group was there already and the deployment names the same person: the account is new.
        assert summary["adminUserCreated"] is True and summary["consoleAdminGranted"] is True
        assert keycloak.group_names_of("admin@example.com") == ["Admin", "launchpad-admins"]

    def test_an_administrator_an_operator_took_out_is_not_put_back_by_the_next_run(self, realm, keycloak):
        admin = next(u for u in keycloak.users.values() if u["username"] == "admin@example.com")
        realm.handler(
            {"action": "remove-from-group", "username": "admin@example.com", "group": "launchpad-admins"}, None
        )
        assert keycloak.group_names_of(admin["email"]) == ["Admin"]
        keycloak.log.clear()

        summary = realm.handler({"action": "initialize"}, None)

        # Who administers the console is what the group says; the deployment does not overrule it.
        assert summary["consoleAdminGranted"] is False
        assert keycloak.group_names_of(admin["email"]) == ["Admin"]
        coa_admins = next(i for i, g in keycloak.groups.items() if g["name"] == "Admin")
        assert [w for w in keycloak.writes() if "/groups/" in w[1]] == [
            ("PUT", f"/platform/users/{admin['id']}/groups/{coa_admins}")
        ]

    def test_a_deployment_without_a_console_has_no_such_group(self, handler_module, keycloak):  # noqa: F811
        summary = handler_module.handler({"action": "initialize"}, None)
        assert summary["consoleAdminGroup"] is None
        assert "launchpad-admins" not in [g["name"] for g in keycloak.groups.values()]

    def test_an_operator_puts_somebody_in_and_takes_them_out(self, realm, keycloak):
        realm.handler({"action": "add-user", "username": "analyst", "groups": ["launchpad-admins"]}, None)
        assert keycloak.group_names_of("analyst@example.com") == ["launchpad-admins"]

        result = realm.handler(
            {"action": "remove-from-group", "username": "analyst", "group": "launchpad-admins"}, None
        )

        assert result == {
            "username": "analyst",
            "email": "analyst@example.com",
            "group": "launchpad-admins",
            "found": True,
            "removed": True,
            "groups": [],
        }
        assert keycloak.group_names_of("analyst@example.com") == []
        # Nothing else about the account changes: it still signs in, as the member it was.
        assert _user(keycloak, "analyst")["enabled"] is True
        assert keycloak.approved("analyst") is True

    def test_taking_out_somebody_who_is_not_in_changes_nothing(self, realm, keycloak):
        keycloak.log.clear()
        result = realm.handler({"action": "remove-from-group", "email": "analyst@example.com", "group": "Admin"}, None)
        assert (result["found"], result["removed"]) == (True, False)
        assert keycloak.writes() == []
        nobody = realm.handler({"action": "remove-from-group", "username": "nobody", "group": "Admin"}, None)
        assert (nobody["found"], nobody["removed"]) == (False, False)

    @pytest.mark.parametrize(
        "event",
        [
            {"username": "analyst"},
            {"username": "analyst", "group": ""},
            {"username": "analyst", "group": "two words"},
            {"group": "launchpad-admins"},
            {"username": "analyst", "email": "analyst@example.com", "group": "launchpad-admins"},
            {"username": "analyst", "group": "launchpad-admins", "all": True},
        ],
    )
    def test_a_malformed_removal_is_refused(self, realm, event):
        with pytest.raises(ValueError):
            realm.handler({"action": "remove-from-group", **event}, None)

    def test_the_read_only_and_the_applications_function_cannot_change_a_group(self, realm, keycloak):
        event = {"action": "remove-from-group", "username": "analyst", "group": "launchpad-admins"}
        for narrow in (realm.directory_handler, realm.applications_handler):
            with pytest.raises(ValueError):
                narrow(dict(event), None)

    @pytest.mark.parametrize("groups", [["launchpad-admins"], ["launchpad-users", "launchpad-admins"]])
    def test_an_approval_cannot_make_a_console_administrator(self, realm, keycloak, groups):
        applicant = keycloak.register("zhangsan")
        with pytest.raises(ValueError):
            realm.applications_handler(
                {"action": "approve-application", "id": applicant, "username": "zhangsan", "groups": groups}, None
            )
        assert keycloak.memberships[applicant] == set()
        assert keycloak.approved("zhangsan") is False

    def test_the_group_cannot_be_put_on_the_list_of_an_approval(self, realm, monkeypatch):
        monkeypatch.setenv("IDP_APPLICATION_GROUPS", "launchpad-users,launchpad-admins")
        with pytest.raises(ValueError, match="launchpad-admins"):
            realm.applications_handler({"action": "list-applications"}, None)


class TestDeletingAnApprovedAccount:
    """The reverse of an approval, for the console's "delete this account" - and nothing wider.

    Deleting the console's row alone would leave the account at the provider, its password
    and its groups, and the person's next sign-in would open a new pending console account.
    So the applications function can delete the account too, but only one that came in
    through the application page and was approved, and that nobody changed since: what the
    console let in, the console may take out.
    """

    def _approved(self, realm, keycloak, name="zhangsan", groups=("launchpad-users",)):
        applicant = keycloak.register(name, f"{name}@corp.example")
        realm.applications_handler(
            {"action": "approve-application", "id": applicant, "username": name, "groups": list(groups)}, None
        )
        assert keycloak.approved(name) is True
        return applicant

    def _delete(self, realm, user_id, username, **more):
        return realm.applications_handler(
            {"action": "delete-approved-account", "id": user_id, "username": username, **more}, None
        )

    def test_the_account_its_groups_and_its_password_are_gone_and_the_name_is_free(self, realm, keycloak, caplog):
        account = self._approved(realm, keycloak)
        keycloak.sessions[account] = [{"id": "s1"}]  # it has signed in since: that holds nothing back here
        with caplog.at_level(logging.INFO):
            result = self._delete(realm, account, "zhangsan", by="local-admin")

        assert result == {"id": account, "username": "zhangsan", "found": True, "deleted": True, "by": "local-admin"}
        assert account not in keycloak.users
        # The log names the account and who decided.
        line = json.loads(caplog.records[-1].getMessage())
        assert line["event"] == "idp_delete-approved-account"
        assert (line["username"], line["deleted"], line["by"]) == ("zhangsan", True, "local-admin")
        # Somebody may apply under the name again, and is an application like any other.
        again = keycloak.register("zhangsan")
        listed = realm.applications_handler({"action": "list-applications"}, None)
        assert [item["id"] for item in listed["applications"]] == [again]

    def test_deleting_twice_changes_nothing_the_second_time(self, realm, keycloak):
        account = self._approved(realm, keycloak)
        self._delete(realm, account, "zhangsan")
        keycloak.log.clear()
        result = self._delete(realm, account, "zhangsan")
        assert (result["found"], result["deleted"]) == (False, False)
        assert keycloak.writes() == []

    def test_an_account_an_operator_opened_is_not_the_console_s_to_delete(self, realm, keycloak):
        analyst = _user(keycloak, "analyst")
        keycloak.log.clear()
        with pytest.raises(ValueError, match="not deleted here.*did not come in through the application page"):
            self._delete(realm, analyst["id"], "analyst")
        assert analyst["id"] in keycloak.users and keycloak.writes() == []

    def test_an_application_nobody_approved_is_rejected_not_deleted_here(self, realm, keycloak):
        applicant = keycloak.register("zhangsan")
        keycloak.log.clear()
        with pytest.raises(ValueError, match="not deleted here.*still an application"):
            self._delete(realm, applicant, "zhangsan")
        assert applicant in keycloak.users and keycloak.writes() == []

    @pytest.mark.parametrize("group", ["launchpad-admins", "Admin", "data-team"])
    def test_an_account_in_a_group_an_approval_cannot_give(self, realm, keycloak, group):
        account = self._approved(realm, keycloak)
        realm.handler({"action": "add-user", "username": "zhangsan", "groups": [group]}, None)
        keycloak.log.clear()
        with pytest.raises(ValueError, match=f"not deleted here.*group.*{group}"):
            self._delete(realm, account, "zhangsan")
        assert account in keycloak.users and keycloak.writes() == []

    def test_an_account_an_operator_gave_an_address_of_its_own(self, realm, keycloak):
        account = self._approved(realm, keycloak)
        realm.handler({"action": "add-user", "username": "zhangsan", "email": "zhang.san@example.com"}, None)
        with pytest.raises(ValueError, match="not deleted here.*address"):
            self._delete(realm, account, "zhangsan")
        assert account in keycloak.users

    def test_the_first_administrator_whatever_the_account_looks_like(self, realm, keycloak, monkeypatch):
        boss = self._approved(realm, keycloak, "boss1")
        monkeypatch.delenv("IDP_ADMIN_EMAIL")
        monkeypatch.setenv("IDP_ADMIN_USERNAME", "boss1")
        with pytest.raises(ValueError, match="first administrator"):
            self._delete(realm, boss, "boss1")
        assert boss in keycloak.users

    def test_the_id_and_the_login_name_must_name_the_same_account(self, realm, keycloak):
        account = self._approved(realm, keycloak)
        other = self._approved(realm, keycloak, "lisi")
        with pytest.raises(ValueError, match="do not belong to the same account"):
            self._delete(realm, account, "lisi")
        with pytest.raises(ValueError, match='"id"'):
            self._delete(realm, "", "zhangsan")
        assert account in keycloak.users and other in keycloak.users

    def test_nothing_is_deleted_while_the_realm_does_not_hold_applications_back(self, realm, keycloak):
        account = self._approved(realm, keycloak)
        keycloak.realms["platform"]["browserFlow"] = "browser"  # bound to another sign-in flow
        with pytest.raises(ValueError, match="nothing is decided now"):
            self._delete(realm, account, "zhangsan")
        assert account in keycloak.users

    def test_an_unknown_key_is_refused_before_anything_is_contacted(self, realm, keycloak):
        account = self._approved(realm, keycloak)
        keycloak.log.clear()
        with pytest.raises(ValueError, match="does not take"):
            self._delete(realm, account, "zhangsan", email="zhangsan@platform.invalid")
        assert keycloak.log == [] and account in keycloak.users

    def test_the_administration_function_takes_the_action_too(self, realm, keycloak):
        account = self._approved(realm, keycloak)
        result = realm.handler({"action": "delete-approved-account", "id": account, "username": "zhangsan"}, None)
        assert result["deleted"] is True and account not in keycloak.users


class TestWhatThePagesSayToSomebodyWhoCannotGetIn:
    """The texts a person meets around the form."""

    WRONG = ("invalidUserMessage", "accountTemporarilyDisabledMessage", "accountPermanentlyDisabledMessage")

    def test_a_refused_sign_in_says_what_may_have_become_of_an_application(self, realm, keycloak):
        # A rejected application is deleted: its login name reads "wrong name or password" like any other.
        # The sentence therefore tells everybody who gets it, and nothing about one login name.
        chinese = keycloak.localization["zh-CN"]["invalidUserMessage"]
        assert chinese.startswith("登录名或密码不正确。")
        assert "申请" in chinese and "管理员" in chinese
        english = keycloak.localization["en"]["invalidUserMessage"]
        assert english.startswith("The login name or the password is not correct.")
        assert "application" in english and "administrator" in english

    @pytest.mark.parametrize("locale", ["zh-CN", "en"])
    def test_every_way_a_sign_in_is_refused_for_its_credentials_reads_the_same(self, realm, keycloak, locale):
        # Keycloak words a locked-out account like a wrong password on purpose. Rewording one and not
        # the others would tell which login names exist.
        texts = keycloak.localization[locale]
        assert len({texts[key] for key in self.WRONG}) == 1

    def test_it_is_a_login_name_everywhere_never_a_user_name(self, realm, keycloak):
        texts = keycloak.localization["zh-CN"]
        for key, text in texts.items():
            assert "用户名" not in text, key
        assert texts["missingUsernameMessage"] == "请输入登录名。"
        assert texts["invalidPasswordNotUsernameMessage"] == "密码不能和登录名相同。"

    def test_the_password_rule_is_one_plain_sentence(self, realm, keycloak):
        # Shown under the field once it is left (the form's own check) and after a submission.
        assert keycloak.localization["zh-CN"]["invalidPasswordMinLengthMessage"] == "密码至少要 {0} 位。"
        assert keycloak.localization["en"]["invalidPasswordMinLengthMessage"] == (
            "The password must be at least {0} characters long."
        )

    def test_the_form_carries_the_login_name_rule_for_the_browser(self, realm, keycloak):
        import re

        username = next(a for a in keycloak.profile["attributes"] if a["name"] == "username")
        annotations = username["annotations"]
        # The rule the entry and the approval apply, in the form a browser's `pattern` takes: the
        # same names in and out. ("-" is escaped: a browser compiles the attribute in a mode
        # where a bare one in a class is an error, and then ignores the whole pattern.)
        pattern = annotations["inputTypePattern"]
        assert pattern == r"[a-z0-9][a-z0-9._\-]{2,31}"
        for name in ("zhangsan", "li.si", "w_w-9", "0day", "a" * 32, "ab", "Admin", "zhang san", "-abc", "a" * 33, ""):
            assert bool(re.fullmatch(pattern, name)) == bool(registration.LOGIN_NAME.fullmatch(name)), name
        assert annotations["inputTypeMaxlength"] == "32"
        # The sentence beneath the field is still there: it is what turns red.
        assert annotations["inputHelperTextAfter"] == "${applicationLoginNameHelp}"
