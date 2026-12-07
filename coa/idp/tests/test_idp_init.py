# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The idempotent identity-provider initializer, against a fake Admin API over real HTTP."""

from __future__ import annotations

import dataclasses

import idp_init
import pytest

ADMIN_EMAIL = "admin@example.com"
ADMIN_PASSWORD = "first-admin-password"  # noqa: S105 - test fixture value


def _initialize(config, **kwargs):
    return idp_init.initialize(config, admin_email=ADMIN_EMAIL, admin_password=ADMIN_PASSWORD, **kwargs)


class TestConfig:
    def test_issuer_and_redirect_uris_follow_the_entry_contract(self, config):
        assert config.public_issuer() == "https://198.51.100.7:8443/idp/realms/platform"
        # The public client is the MCP proxy's: its code goes to a loopback address on the person's own
        # machine. No page of the entry, of the console or of any other origin signs in through it.
        assert config.redirect_uris == ["http://localhost:9876/oauth/callback"]
        assert config.web_origins == []
        assert config.post_logout_redirect_uris == []
        assert config.client_id == idp_init.DEFAULT_CLIENT_ID == "coa-mcp-cli"

    def test_extra_redirect_uris_are_added(self, config):
        dev = dataclasses.replace(config, extra_redirect_uris=("http://localhost:5173/authenticate/",))
        assert "http://localhost:5173/authenticate/" in dev.redirect_uris

    @pytest.mark.parametrize(
        "uri",
        [
            "https://198.51.100.7:8443/authenticate/",
            "https://198.51.100.8:8443/authenticate/",
            "https://console.example.com/callback",
            "http://attacker.example/oauth/callback",
        ],
    )
    def test_an_extra_redirect_uri_is_a_loopback_address_and_never_a_page_of_some_origin(self, config, uri):
        with pytest.raises(ValueError, match="loopback addresses only"):
            dataclasses.replace(config, extra_redirect_uris=(uri,))

    def test_a_reserved_client_id_cannot_be_the_public_client(self, config):
        with pytest.raises(ValueError, match="^client_id 'coa-web' is reserved$"):
            dataclasses.replace(config, client_id="coa-web")

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("entry_origin", "https://198.51.100.7:8443/"),
            ("entry_origin", "https://198.51.100.7:8443/idp"),
            ("entry_origin", "198.51.100.7:8443"),
            ("base_url", "http://idp.internal:8080/idp/"),
            ("base_url", "ftp://idp.internal/idp"),
            ("bootstrap_client_secret", ""),
        ],
    )
    def test_malformed_values_are_rejected(self, config, field, value):
        with pytest.raises(ValueError):
            dataclasses.replace(config, **{field: value})

    def test_the_secret_is_not_in_the_repr(self, config):
        assert config.bootstrap_client_secret not in repr(config)

    def test_config_from_env(self):
        config = idp_init.config_from_env(
            {
                "IDP_BASE_URL": "http://idp.internal:8080/idp",
                "IDP_ENTRY_ORIGIN": "https://198.51.100.7:8443",
                "IDP_BOOTSTRAP_CLIENT_ID": "boot",
                "IDP_BOOTSTRAP_CLIENT_SECRET": "s",
                "IDP_EXTRA_REDIRECT_URIS": "http://localhost:5173/authenticate/, ",
                "IDP_ADMIN_GROUP": "Owners",
            }
        )
        assert config.admin_group == "Owners"
        assert config.extra_redirect_uris == ("http://localhost:5173/authenticate/",)
        assert config.public_issuer() == "https://198.51.100.7:8443/idp/realms/platform"


class TestInitialize:
    def test_first_run_creates_realm_client_mapper_group_and_admin(self, keycloak, config):
        summary = _initialize(config)

        assert summary == {
            "issuer": "https://198.51.100.7:8443/idp/realms/platform",
            "clientId": "coa-mcp-cli",
            "groupClaim": "groups",
            "adminGroup": "Admin",
            # No console in this deployment, so no group of console administrators either.
            "consoleAdminGroup": None,
            "adminUsername": ADMIN_EMAIL,
            "adminEmail": ADMIN_EMAIL,
            "realmCreated": True,
            "adminUserCreated": True,
            "adminEnabled": True,
            "previousAdminDemoted": False,
            "previousConsoleAdminDemoted": False,
            "consoleAdminGranted": False,
            "loginClients": [],
            # No console in this deployment, so nobody could decide an application: the page is closed.
            "applications": {
                "browserFlow": "platform-browser",
                "registrationFlow": "platform-registration",
                "gateInstalled": True,
                "accountsApproved": 0,
                "accountsRepaired": [],
                "unclassified": [],
                "open": False,
                "reason": "no console",
                "pending": 0,
                "limit": 100,
            },
        }
        realm = keycloak.realms["platform"]
        assert realm["registrationAllowed"] is False
        assert realm["duplicateEmailsAllowed"] is False
        assert realm["editUsernameAllowed"] is False
        # Ten minutes for a client without a lifetime of its own (the account pages); the proxy has its own.
        assert realm["accessTokenLifespan"] == 600
        assert realm["ssoSessionIdleTimeout"] == 86400
        # Not rotated: no browser holds a refresh token, and the two holders there are do not survive rotation.
        assert realm["revokeRefreshToken"] is False

        client = keycloak.client("coa-mcp-cli")
        assert client["publicClient"] is True
        assert client["standardFlowEnabled"] is True
        assert client["directAccessGrantsEnabled"] is False
        assert client["implicitFlowEnabled"] is False
        assert client["attributes"]["pkce.code.challenge.method"] == "S256"
        assert client["attributes"]["post.logout.redirect.uris"] == ""
        assert client["redirectUris"] == config.redirect_uris == ["http://localhost:9876/oauth/callback"]
        # No page may call the token endpoint for it, and none receives its code.
        assert client["webOrigins"] == []
        assert not [uri for uri in client["redirectUris"] if uri.startswith("https://")]
        # One hour: the proxy takes one token per run and does not renew it.
        assert client["attributes"]["access.token.lifespan"] == "3600"
        assert "secret" not in client

        (mapper,) = keycloak.mappers[client["id"]].values()
        assert mapper["protocolMapper"] == "oidc-group-membership-mapper"
        assert mapper["config"]["claim.name"] == "groups"
        assert mapper["config"]["full.path"] == "false"
        assert mapper["config"]["id.token.claim"] == "true"

        (user,) = keycloak.users.values()
        assert user["username"] == user["email"] == ADMIN_EMAIL
        assert user["emailVerified"] is True
        # The initial password gets the administrator in once: the first sign-in asks for a new one.
        assert keycloak.passwords[user["id"]] == {"type": "password", "value": ADMIN_PASSWORD, "temporary": True}
        assert keycloak.group_names_of(ADMIN_EMAIL) == ["Admin"]

    def test_user_profile_locks_email_and_relaxes_names(self, keycloak, config):
        _initialize(config)
        attributes = {a["name"]: a for a in keycloak.profile["attributes"]}
        assert attributes["email"]["permissions"]["edit"] == ["admin"]
        # Required of whoever creates the account for somebody, never typed by the person: an
        # application has no address of its own, only the contact address below.
        assert attributes["email"]["required"] == {"roles": ["admin"]}
        assert attributes["username"]["permissions"]["edit"] == ["admin"]
        assert "firstName" not in attributes and "lastName" not in attributes
        contact = attributes["contactEmail"]
        assert contact["required"] == {"roles": ["user"]}
        assert contact["validations"] == {"email": {}, "length": {"max": 254}}
        assert keycloak.profile["groups"] == [{"name": "user-metadata"}]

    def test_second_run_creates_nothing_and_keeps_the_password(self, keycloak, config):
        _initialize(config)
        clients, groups, users = dict(keycloak.clients), dict(keycloak.groups), dict(keycloak.users)
        passwords = dict(keycloak.passwords)
        keycloak.log.clear()

        summary = idp_init.initialize(config, admin_email=ADMIN_EMAIL, admin_password="a-different-password")

        assert summary["realmCreated"] is False
        assert summary["adminUserCreated"] is False
        assert [w for w in keycloak.writes() if w[0] == "POST"] == []
        assert not any(path.endswith("/reset-password") for _m, path in keycloak.writes())
        assert keycloak.clients.keys() == clients.keys()
        assert keycloak.groups == groups
        assert keycloak.users.keys() == users.keys()
        assert keycloak.passwords == passwords

    def test_reset_admin_password_sets_it_again(self, keycloak, config):
        _initialize(config)
        idp_init.initialize(
            config, admin_email=ADMIN_EMAIL, admin_password="rotated-password", reset_admin_password=True
        )
        (stored,) = keycloak.passwords.values()
        assert stored["value"] == "rotated-password"

    def test_drift_is_repaired_and_server_side_extras_are_kept(self, keycloak, config):
        _initialize(config)
        client = keycloak.client("coa-mcp-cli")
        client["redirectUris"] = ["https://attacker.example/*"]
        client["directAccessGrantsEnabled"] = True
        (mapper,) = keycloak.mappers[client["id"]].values()
        mapper["config"]["full.path"] = "true"
        keycloak.realms["platform"]["registrationAllowed"] = True

        _initialize(config)

        client = keycloak.client("coa-mcp-cli")
        assert client["redirectUris"] == config.redirect_uris
        assert client["directAccessGrantsEnabled"] is False
        assert client["attributes"]["server.default"] == "kept"
        (mapper,) = keycloak.mappers[client["id"]].values()
        assert mapper["config"]["full.path"] == "false"
        assert mapper["config"]["server.added"] == "true"
        assert keycloak.realms["platform"]["registrationAllowed"] is False

    @pytest.mark.parametrize("reset", [False, True], ids=["a plain run", "a run that resets the password"])
    def test_a_disabled_admin_stays_disabled(self, keycloak, config, reset):
        """A deployment does not overrule the operator who disabled the first administrator; enable-user does."""
        _initialize(config)
        (user,) = keycloak.users.values()
        user["enabled"] = False
        keycloak.log.clear()

        summary = idp_init.initialize(
            config, admin_email=ADMIN_EMAIL, admin_password="rotated-password", reset_admin_password=reset
        )

        (user,) = keycloak.users.values()
        assert user["enabled"] is False and summary["adminEnabled"] is False
        if reset:
            assert keycloak.passwords[user["id"]]["value"] == "rotated-password"
        assert [path for method, path, body in keycloak.log if "/users/" in path and "enabled" in (body or {})] == []
        assert idp_init.set_user_enabled(idp_init.KeycloakAdmin(config), config, None, True, username=user["username"])
        assert _initialize(config)["adminEnabled"] is True

    def test_the_admin_email_is_lower_cased(self, keycloak, config):
        summary = idp_init.initialize(config, admin_email=" Admin@Example.COM ", admin_password=ADMIN_PASSWORD)
        assert summary["adminEmail"] == ADMIN_EMAIL
        (user,) = keycloak.users.values()
        assert user["email"] == ADMIN_EMAIL


class TestHardening:
    """Nothing but the public client's code flow can turn a password or a secret into tokens."""

    def test_default_clients_that_sign_people_in_are_disabled(self, keycloak, config):
        _initialize(config)
        for client_id in ("admin-cli", "security-admin-console", "broker"):
            assert keycloak.client(client_id)["enabled"] is False, client_id

    def test_no_client_in_the_realm_keeps_a_direct_grant(self, keycloak, config):
        _initialize(config)
        for client in keycloak.clients.values():
            if client["realm"] != "platform":
                continue
            assert not client.get("directAccessGrantsEnabled"), client["clientId"]
            assert not client.get("implicitFlowEnabled"), client["clientId"]
            assert not client.get("serviceAccountsEnabled"), client["clientId"]

    def test_the_account_pages_and_the_role_holder_stay_enabled(self, keycloak, config):
        _initialize(config)
        enabled = sorted(c["clientId"] for c in keycloak.clients.values() if c["realm"] == "platform" and c["enabled"])
        assert enabled == ["account", "account-console", "coa-mcp-cli", "realm-management"]

    def test_a_client_someone_re_enabled_is_switched_off_again(self, keycloak, config):
        _initialize(config)
        keycloak.client("admin-cli").update(enabled=True, directAccessGrantsEnabled=True)
        _initialize(config)
        assert keycloak.client("admin-cli")["enabled"] is False
        assert keycloak.client("admin-cli")["directAccessGrantsEnabled"] is False

    def test_coa_web_has_no_optional_scope_so_offline_access_cannot_be_requested(self, keycloak, config):
        _initialize(config)
        assert keycloak.optional_scopes[keycloak.client("coa-mcp-cli")["id"]] == []
        keycloak.optional_scopes[keycloak.client("coa-mcp-cli")["id"]].append({"id": "x", "name": "offline_access"})
        _initialize(config)
        assert keycloak.optional_scopes[keycloak.client("coa-mcp-cli")["id"]] == []

    def test_offline_sessions_are_capped_and_events_are_logged(self, keycloak, config):
        _initialize(config)
        realm = keycloak.realms["platform"]
        assert realm["offlineSessionMaxLifespanEnabled"] is True
        assert realm["offlineSessionMaxLifespan"] == 30 * 24 * 3600
        assert realm["eventsEnabled"] is True
        assert realm["eventsListeners"] == ["jboss-logging"]
        assert realm["adminEventsEnabled"] is True
        assert realm["adminEventsDetailsEnabled"] is False

    def test_the_master_realm_is_locked_down_but_the_bootstrap_account_survives(self, keycloak, config):
        _initialize(config)
        assert keycloak.realms["master"]["bruteForceProtected"] is True
        enabled = sorted(
            c["clientId"]
            for c in keycloak.clients.values()
            if c["realm"] == "master" and c["enabled"] and not c.get("bearerOnly")
        )
        assert enabled == [config.bootstrap_client_id]
        assert keycloak.client(config.bootstrap_client_id, "master")["serviceAccountsEnabled"] is True
        # and it still works
        _initialize(config)

    def test_a_second_run_writes_nothing_to_the_default_clients(self, keycloak, config):
        _initialize(config)
        keycloak.log.clear()
        _initialize(config)
        coa_web = keycloak.client("coa-mcp-cli")["id"]
        client_writes = [path for method, path in keycloak.writes() if "/clients/" in path and coa_web not in path]
        assert client_writes == []


class TestAdminChange:
    def test_the_previous_admin_leaves_the_admin_group_but_keeps_the_account(self, keycloak, config):
        _initialize(config)
        summary = idp_init.initialize(
            config, admin_email="owner@example.com", admin_password=ADMIN_PASSWORD, previous_admin=ADMIN_EMAIL
        )
        assert summary["previousAdminDemoted"] is True
        assert keycloak.group_names_of("owner@example.com") == ["Admin"]
        assert keycloak.group_names_of(ADMIN_EMAIL) == []
        assert len(keycloak.users) == 2

    def test_with_a_console_the_previous_admin_leaves_the_console_administrators_as_well(self, keycloak, config):
        import dataclasses

        with_console = dataclasses.replace(
            config, login_clients=(idp_init.launchpad_login_client("https://198.51.100.8:8443"),)
        )
        first = idp_init.initialize(with_console, admin_username="old-owner", admin_password=ADMIN_PASSWORD)
        assert first["consoleAdminGranted"] is True
        assert keycloak.group_names_of("old-owner@platform.invalid") == ["Admin", "launchpad-admins"]

        summary = idp_init.initialize(
            with_console, admin_username="new-owner", admin_password=ADMIN_PASSWORD, previous_admin="old-owner"
        )

        # Reported apart: the group COA reads, and the group the console reads.
        assert summary["previousAdminDemoted"] is True
        assert summary["previousConsoleAdminDemoted"] is True
        assert summary["consoleAdminGranted"] is True
        assert keycloak.group_names_of("old-owner@platform.invalid") == []
        assert keycloak.group_names_of("new-owner@platform.invalid") == ["Admin", "launchpad-admins"]
        assert len(keycloak.users) == 2

    def test_a_new_admin_that_already_had_an_account_becomes_a_console_administrator(self, keycloak, config):
        import dataclasses

        with_console = dataclasses.replace(
            config, login_clients=(idp_init.launchpad_login_client("https://198.51.100.8:8443"),)
        )
        idp_init.initialize(with_console, admin_username="old-owner", admin_password=ADMIN_PASSWORD)
        admin = idp_init.KeycloakAdmin(with_console)
        idp_init.ensure_user(
            admin, with_console, username="new-owner", email="new-owner@example.com", password="temporary-pass-1"
        )

        summary = idp_init.initialize(
            with_console, admin_username="new-owner", admin_password=ADMIN_PASSWORD, previous_admin="old-owner"
        )

        assert summary["adminUserCreated"] is False and summary["consoleAdminGranted"] is True
        # (named without an address, the account's address is brought to the made-up one)
        assert keycloak.group_names_of("new-owner@platform.invalid") == ["Admin", "launchpad-admins"]
        assert keycloak.group_names_of("old-owner@platform.invalid") == []

    def test_without_a_console_there_is_no_second_group_to_leave(self, keycloak, config):
        _initialize(config)
        summary = idp_init.initialize(
            config, admin_email="owner@example.com", admin_password=ADMIN_PASSWORD, previous_admin=ADMIN_EMAIL
        )
        assert summary["previousAdminDemoted"] is True
        assert summary["previousConsoleAdminDemoted"] is False
        assert summary["consoleAdminGranted"] is False

    def test_the_same_admin_is_not_demoted(self, keycloak, config):
        _initialize(config)
        summary = _initialize(config, previous_admin=" Admin@Example.com ")
        assert summary["previousAdminDemoted"] is False
        assert keycloak.group_names_of(ADMIN_EMAIL) == ["Admin"]

    def test_an_unknown_previous_admin_is_ignored(self, keycloak, config):
        summary = _initialize(config, previous_admin="gone@example.com")
        assert summary["previousAdminDemoted"] is False


class TestFirstAdministratorByLoginName:
    """The first administrator signs in as ``admin``; an e-mail is optional (docs/cn/interfaces/idp.md §8)."""

    def _admin(self, keycloak):
        (user,) = keycloak.users.values()
        return user

    def test_a_login_name_alone_makes_an_account_that_can_sign_in_everywhere(self, keycloak, config):
        summary = idp_init.initialize(config, admin_username="admin", admin_password=ADMIN_PASSWORD)

        assert summary["adminUsername"] == "admin"
        assert summary["adminEmail"] == "admin@platform.invalid"
        user = self._admin(keycloak)
        assert user["username"] == "admin"
        # COA and the Launchpad console both refuse a token without an e-mail claim, and the realm
        # refuses to sign in an unverified address: the account gets one that nobody else can own.
        assert user["email"] == "admin@platform.invalid"
        assert user["emailVerified"] is True
        assert user["enabled"] is True
        assert keycloak.group_names_of("admin@platform.invalid") == ["Admin"]
        assert keycloak.passwords[user["id"]] == {"type": "password", "value": ADMIN_PASSWORD, "temporary": True}
        # The realm does not force the login name to be the address.
        assert keycloak.realms["platform"]["registrationEmailAsUsername"] is False
        assert keycloak.realms["platform"]["loginWithEmailAllowed"] is True

    def test_the_placeholder_address_is_under_the_realm_and_cannot_be_a_real_mailbox(self, config):
        assert idp_init.first_administrator(config, "admin", None) == ("admin", "admin@platform.invalid")
        assert idp_init.placeholder_email("ops.lead") == f"ops.lead@{idp_init.REALM}.invalid"

    def test_a_login_name_and_an_address_are_kept_as_given(self, keycloak, config):
        summary = idp_init.initialize(
            config, admin_username="Admin", admin_email="Owner@Example.com", admin_password=ADMIN_PASSWORD
        )
        assert (summary["adminUsername"], summary["adminEmail"]) == ("admin", "owner@example.com")
        user = self._admin(keycloak)
        assert (user["username"], user["email"]) == ("admin", "owner@example.com")

    def test_an_address_alone_is_the_login_name_too(self, keycloak, config):
        summary = idp_init.initialize(config, admin_email=ADMIN_EMAIL, admin_password=ADMIN_PASSWORD)
        assert (summary["adminUsername"], summary["adminEmail"]) == (ADMIN_EMAIL, ADMIN_EMAIL)
        user = self._admin(keycloak)
        assert user["username"] == user["email"] == ADMIN_EMAIL

    def test_neither_is_refused_before_anything_is_created(self, keycloak, config):
        for username, email in ((None, None), ("", "  ")):
            with pytest.raises(ValueError, match="login name or an e-mail"):
                idp_init.initialize(config, admin_username=username, admin_email=email, admin_password=ADMIN_PASSWORD)
        assert "platform" not in keycloak.realms

    @pytest.mark.parametrize(
        "username", ["ad", "-admin", "admin!", "ad min", "a" * 33, "admin/x", "管理员", "admin@", "@example.com"]
    )
    def test_a_login_name_that_is_neither_a_plain_name_nor_an_address_is_refused(self, keycloak, config, username):
        with pytest.raises(ValueError, match="login name|not an e-mail address"):
            idp_init.initialize(config, admin_username=username, admin_password=ADMIN_PASSWORD)
        assert "platform" not in keycloak.realms

    def test_what_fails_today_an_address_that_is_just_admin_is_refused_with_the_reason(self, keycloak, config):
        """``admin`` in the e-mail variable: refused, and before the realm exists."""
        with pytest.raises(ValueError, match="not an e-mail address: 'admin'"):
            idp_init.initialize(config, admin_email="admin", admin_password=ADMIN_PASSWORD)
        assert "platform" not in keycloak.realms

    def test_running_again_creates_nothing_and_keeps_the_password_the_administrator_chose(self, keycloak, config):
        idp_init.initialize(config, admin_username="admin", admin_password=ADMIN_PASSWORD)
        user = self._admin(keycloak)
        keycloak.passwords[user["id"]] = {"type": "password", "value": "chosen-by-the-admin", "temporary": False}
        keycloak.log.clear()

        summary = idp_init.initialize(config, admin_username="admin", admin_password="something-else")

        assert summary["adminUserCreated"] is False
        assert len(keycloak.users) == 1
        assert keycloak.passwords[user["id"]]["value"] == "chosen-by-the-admin"
        assert not [path for method, path in keycloak.writes() if "/users" in path and method == "POST"]

    def test_a_reset_gives_a_temporary_password_again(self, keycloak, config):
        idp_init.initialize(config, admin_username="admin", admin_password=ADMIN_PASSWORD)
        idp_init.initialize(config, admin_username="admin", admin_password="reset-value", reset_admin_password=True)
        user = self._admin(keycloak)
        assert keycloak.passwords[user["id"]] == {"type": "password", "value": "reset-value", "temporary": True}

    def test_giving_the_account_a_real_address_later_changes_the_address_not_the_account(self, keycloak, config):
        idp_init.initialize(config, admin_username="admin", admin_password=ADMIN_PASSWORD)
        before = self._admin(keycloak)["id"]

        summary = idp_init.initialize(
            config, admin_username="admin", admin_email="owner@example.com", admin_password=ADMIN_PASSWORD
        )

        user = self._admin(keycloak)
        assert user["id"] == before
        assert (user["username"], user["email"], user["emailVerified"]) == ("admin", "owner@example.com", True)
        assert summary["adminUserCreated"] is False

    def test_an_address_that_another_account_has_is_not_taken_over(self, keycloak, config):
        idp_init.initialize(config, admin_username="admin", admin_password=ADMIN_PASSWORD)
        admin = idp_init.KeycloakAdmin(config)
        idp_init.ensure_user(admin, config, email="analyst@example.com", password="temporary-pass-1", temporary=True)

        with pytest.raises(ValueError, match="already belongs to another account"):
            idp_init.initialize(
                config, admin_username="admin", admin_email="analyst@example.com", admin_password=ADMIN_PASSWORD
            )
        assert self._user_named(keycloak, "admin")["email"] == "admin@platform.invalid"
        assert self._user_named(keycloak, "analyst@example.com")["email"] == "analyst@example.com"

    def _user_named(self, keycloak, username):
        return next(u for u in keycloak.users.values() if u["username"] == username)

    def test_a_new_login_name_is_a_new_administrator_and_the_previous_one_is_demoted(self, keycloak, config):
        idp_init.initialize(config, admin_username="admin", admin_password=ADMIN_PASSWORD)
        summary = idp_init.initialize(
            config, admin_username="root-admin", admin_password=ADMIN_PASSWORD, previous_admin="admin"
        )
        assert summary["previousAdminDemoted"] is True
        assert keycloak.group_names_of("root-admin@platform.invalid") == ["Admin"]
        assert keycloak.group_names_of("admin@platform.invalid") == []
        assert len(keycloak.users) == 2

    def test_add_user_still_makes_accounts_whose_login_name_is_their_address(self, keycloak, config):
        idp_init.initialize(config, admin_username="admin", admin_password=ADMIN_PASSWORD)
        admin = idp_init.KeycloakAdmin(config)
        idp_init.ensure_user(admin, config, email="analyst@example.com", password="temporary-pass-1", temporary=True)
        assert self._user_named(keycloak, "analyst@example.com")["email"] == "analyst@example.com"
        # ... and finds the administrator by its address, without making a second account.
        _id, created = idp_init.ensure_user(admin, config, email="admin@platform.invalid", password=None)
        assert created is False
        assert len(keycloak.users) == 2


class TestUsersAndGroups:
    def test_add_a_user_with_a_temporary_password_and_groups(self, keycloak, config):
        _initialize(config)
        admin = idp_init.KeycloakAdmin(config)
        user_id, created = idp_init.ensure_user(
            admin, config, email="analyst@example.com", password="temp-password-1", groups=("Analysts",), temporary=True
        )
        assert created is True
        assert keycloak.passwords[user_id]["temporary"] is True
        assert keycloak.group_names_of("analyst@example.com") == ["Analysts"]

    def test_an_existing_user_keeps_its_password_and_gains_groups(self, keycloak, config):
        _initialize(config)
        admin = idp_init.KeycloakAdmin(config)
        user_id, _ = idp_init.ensure_user(admin, config, email="a@example.com", password="temp-password-1")
        _, created = idp_init.ensure_user(admin, config, email="a@example.com", password=None, groups=("Admin",))
        assert created is False
        assert keycloak.passwords[user_id]["value"] == "temp-password-1"
        assert keycloak.group_names_of("a@example.com") == ["Admin"]
        assert len(keycloak.groups) == 1

    def test_creating_a_user_without_a_password_is_refused(self, keycloak, config):
        _initialize(config)
        with pytest.raises(ValueError, match="password is required"):
            idp_init.ensure_user(idp_init.KeycloakAdmin(config), config, email="a@example.com", password=None)
        assert len(keycloak.users) == 1

    @pytest.mark.parametrize("name", ["", "Data Team", "a,b", "/Admin", "a/b"])
    def test_group_names_the_authorizer_would_split_are_refused(self, keycloak, config, name):
        _initialize(config)
        with pytest.raises(ValueError, match="group name"):
            idp_init.ensure_group(idp_init.KeycloakAdmin(config), config, name)

    def test_delete_user(self, keycloak, config):
        _initialize(config)
        admin = idp_init.KeycloakAdmin(config)
        idp_init.ensure_user(admin, config, email="a@example.com", password="temp-password-1")
        assert idp_init.delete_user(admin, config, "A@example.com") is True
        assert idp_init.delete_user(admin, config, "a@example.com") is False
        assert [u["email"] for u in keycloak.users.values()] == [ADMIN_EMAIL]

    @pytest.mark.parametrize("email", ["", "no-at-sign", "a@", "@b", "a b@example.com", "a@b@c"])
    def test_malformed_emails_are_refused(self, email):
        with pytest.raises(ValueError, match="not an e-mail"):
            idp_init.normalize_email(email)

    def test_generated_passwords_satisfy_the_realm_policy(self):
        first, second = idp_init.generate_password(), idp_init.generate_password()
        assert len(first) >= 12
        assert first.isalnum()
        assert first != second


class TestTransport:
    def test_one_token_serves_many_calls(self, keycloak, config):
        _initialize(config)
        assert keycloak.token_requests == 1

    def test_a_wrong_bootstrap_secret_fails_without_echoing_it(self, keycloak, config):
        bad = dataclasses.replace(config, bootstrap_client_secret="wrong-secret-value")
        with pytest.raises(idp_init.IdpError, match="bootstrap admin login failed: HTTP 401") as excinfo:
            _initialize(bad)
        assert "wrong-secret-value" not in str(excinfo.value)
        assert "platform" not in keycloak.realms

    def test_a_failed_call_names_the_path_but_not_the_request_body(self, keycloak, config):
        _initialize(config)
        keycloak.fail_next = (400, "invalidPasswordMinLengthMessage")
        with pytest.raises(idp_init.IdpError) as excinfo:
            idp_init.ensure_user(
                idp_init.KeycloakAdmin(config),
                config,
                email=ADMIN_EMAIL,
                password="secret-pw-value",
                reset_password=True,
            )
        message = str(excinfo.value)
        assert excinfo.value.status == 400
        assert "invalidPasswordMinLengthMessage" in message
        assert "secret-pw-value" not in message

    def test_an_unreachable_provider_is_an_idp_error(self, config):
        gone = dataclasses.replace(config, base_url="http://127.0.0.1:9/idp")
        with pytest.raises(idp_init.IdpError, match="cannot reach the identity provider"):
            _initialize(gone)

    def test_wait_until_ready_returns_once_the_master_realm_answers(self, keycloak, config):
        idp_init.wait_until_ready(config, timeout_s=5, interval_s=0.01)

    def test_wait_until_ready_gives_up_after_the_timeout(self, keycloak, config):
        keycloak.ready = False
        with pytest.raises(idp_init.IdpError, match="not ready after"):
            idp_init.wait_until_ready(config, timeout_s=0.05, interval_s=0.01)


class TestMain:
    def test_main_prints_the_summary_and_no_secret(self, keycloak, config, monkeypatch, capsys):
        monkeypatch.setenv("IDP_BASE_URL", config.base_url)
        monkeypatch.setenv("IDP_ENTRY_ORIGIN", config.entry_origin)
        monkeypatch.setenv("IDP_BOOTSTRAP_CLIENT_ID", config.bootstrap_client_id)
        monkeypatch.setenv("IDP_BOOTSTRAP_CLIENT_SECRET", config.bootstrap_client_secret)
        monkeypatch.setenv("IDP_ADMIN_EMAIL", ADMIN_EMAIL)
        monkeypatch.setenv("IDP_ADMIN_PASSWORD", ADMIN_PASSWORD)
        assert idp_init.main() == 0
        out = capsys.readouterr().out
        assert '"issuer": "https://198.51.100.7:8443/idp/realms/platform"' in out
        assert ADMIN_PASSWORD not in out
        assert config.bootstrap_client_secret not in out

    def test_main_reports_a_missing_variable(self, monkeypatch, capsys):
        for name in ("IDP_BASE_URL", "IDP_ENTRY_ORIGIN", "IDP_BOOTSTRAP_CLIENT_ID", "IDP_BOOTSTRAP_CLIENT_SECRET"):
            monkeypatch.delenv(name, raising=False)
        assert idp_init.main() == 2
        assert "missing environment variable IDP_BASE_URL" in capsys.readouterr().err
