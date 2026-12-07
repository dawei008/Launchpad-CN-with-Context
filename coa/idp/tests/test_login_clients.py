# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The shared realm: its neutral name, the closed registration, and login clients of other applications."""

from __future__ import annotations

import dataclasses
import json
import logging
from typing import Any

import idp_init
import pytest

from .test_handler import (  # noqa: F401 - fixtures
    RATE_TABLE,
    SERVICE_SECRET,
    _cfn,
    handler_module,
    secrets_manager,
    service,
)

ADMIN_EMAIL = "admin@example.com"
ADMIN_PASSWORD = "first-admin-password"  # noqa: S105 - test fixture value
ENTRY_ORIGIN = "https://198.51.100.7:8443"
LAUNCHPAD_ORIGIN = "https://198.51.100.9:8443"
LAUNCHPAD_CALLBACK = f"{LAUNCHPAD_ORIGIN}/api/auth/oidc/callback"
LAUNCHPAD_LOGOUT_NOTICE = f"{LAUNCHPAD_ORIGIN}/api/auth/oidc/backchannel-logout"
LOGIN_SECRET_PREFIX = "coa-dev-idp/login/"  # noqa: S105 - a secret's name prefix
LAUNCHPAD_SECRET = f"{LOGIN_SECRET_PREFIX}launchpad-web"


def _initialize(config: idp_init.IdpConfig, **kwargs: Any) -> dict[str, Any]:
    return idp_init.initialize(config, admin_email=ADMIN_EMAIL, admin_password=ADMIN_PASSWORD, **kwargs)


def _spec(**overrides: Any) -> idp_init.LoginClient:
    values: dict[str, Any] = {
        "client_id": "reports-web",
        "redirect_uris": ("https://198.51.100.20:8443/callback",),
        "post_logout_redirect_uris": ("https://198.51.100.20:8443/",),
        "audience": "reports-api",
    }
    values.update(overrides)
    return idp_init.LoginClient(**values)


def _mappers(keycloak: Any, client_id: str) -> dict[str, dict[str, Any]]:
    client = keycloak.client(client_id)
    return {m["name"]: m for m in keycloak.mappers[client["id"]].values()}


def _scope_names(keycloak: Any, client_id: str, kind: str) -> list[str]:
    client = keycloak.client(client_id)
    scopes = keycloak.default_scopes if kind == "default" else keycloak.optional_scopes
    return sorted(scope["name"] for scope in scopes[client["id"]])


@pytest.fixture()
def admin(keycloak, config):
    _initialize(config)
    return idp_init.KeycloakAdmin(config)


class TestRealm:
    """The realm is the environment's, not one product's: one neutral name, fixed, not a setting."""

    def test_the_name_and_display_name_name_no_product(self, keycloak, config):
        summary = _initialize(config)
        assert idp_init.REALM == "platform"
        assert list(keycloak.realms) == ["master", "platform"]
        assert summary["issuer"] == config.public_issuer() == f"{ENTRY_ORIGIN}/idp/realms/platform"
        display_name = keycloak.realms["platform"]["displayName"]
        assert display_name == idp_init.REALM_DISPLAY_NAME
        for product in ("coa", "context", "ontology", "launchpad"):
            assert product not in idp_init.REALM
            assert product not in display_name.lower()

    def test_the_realm_is_never_the_administration_realm(self):
        assert idp_init.REALM != idp_init.MASTER_REALM == "master"

    @pytest.mark.parametrize(
        "variables",
        [
            {"IDP_REALM": "lab", "IDP_REALM_DISPLAY_NAME": "Lab sign-in"},
            {"IDP_REALM": "master"},
            {"IDP_REALM": "", "IDP_REALM_DISPLAY_NAME": ""},
        ],
    )
    def test_no_environment_variable_names_another_realm(self, keycloak, config, variables):
        """A second realm would be a second, empty set of accounts beside the first: there is no such setting."""
        env = {
            "IDP_BASE_URL": config.base_url,
            "IDP_ENTRY_ORIGIN": config.entry_origin,
            "IDP_BOOTSTRAP_CLIENT_ID": config.bootstrap_client_id,
            "IDP_BOOTSTRAP_CLIENT_SECRET": config.bootstrap_client_secret,
        }
        named = idp_init.config_from_env({**env, **variables})
        assert named == idp_init.config_from_env(env)
        assert named.public_issuer() == f"{ENTRY_ORIGIN}/idp/realms/platform"
        _initialize(named)
        assert list(keycloak.realms) == ["master", "platform"]
        assert keycloak.realms["platform"]["displayName"] == idp_init.REALM_DISPLAY_NAME

    @pytest.mark.parametrize("field", ["realm", "realm_display_name"])
    def test_the_configuration_has_no_realm_field(self, config, field):
        assert field not in {f.name for f in dataclasses.fields(config)}
        with pytest.raises(TypeError):
            dataclasses.replace(config, **{field: "lab"})


class TestRegistrationAndUnverifiedEmail:
    """Nobody creates their own account, and an address nobody vouched for never reaches a token."""

    def test_registration_is_closed_and_an_unverified_address_cannot_finish_signing_in(self, keycloak, config):
        _initialize(config)
        realm = keycloak.realms["platform"]
        assert realm["registrationAllowed"] is False
        assert realm["resetPasswordAllowed"] is False
        assert realm["duplicateEmailsAllowed"] is False
        # With no mail server the verification the realm demands cannot be completed.
        assert realm["verifyEmail"] is True
        assert "smtpServer" not in realm

    def test_both_are_put_back_on_the_next_run(self, keycloak, config):
        _initialize(config)
        keycloak.realms["platform"].update(registrationAllowed=True, verifyEmail=False)
        _initialize(config)
        assert keycloak.realms["platform"]["registrationAllowed"] is False
        assert keycloak.realms["platform"]["verifyEmail"] is True

    def test_only_the_operator_marks_an_address_verified_and_the_user_cannot_change_it(self, keycloak, config):
        _initialize(config)
        admin = idp_init.KeycloakAdmin(config)
        idp_init.ensure_user(admin, config, email="analyst@example.com", password="temporary-pass-1", temporary=True)
        assert all(user["emailVerified"] is True for user in keycloak.users.values())
        attributes = {a["name"]: a for a in keycloak.profile["attributes"]}
        assert attributes["email"]["permissions"]["edit"] == ["admin"]

    def test_add_user_clears_the_verification_an_earlier_sign_in_attempt_left_pending(self, keycloak, config):
        """On Keycloak the failed attempt leaves VERIFY_EMAIL on the account, verified or not."""
        _initialize(config)
        admin = idp_init.KeycloakAdmin(config)
        idp_init.ensure_user(admin, config, email="analyst@example.com", password="temporary-pass-1", temporary=True)
        user = next(u for u in keycloak.users.values() if u["email"] == "analyst@example.com")
        user.update(emailVerified=False, requiredActions=["VERIFY_EMAIL", "UPDATE_PASSWORD"])

        idp_init.ensure_user(admin, config, email="analyst@example.com", password=None)

        user = next(u for u in keycloak.users.values() if u["email"] == "analyst@example.com")
        assert user["emailVerified"] is True
        # Only the verification goes; the password change the user still owes stays.
        assert user["requiredActions"] == ["UPDATE_PASSWORD"]

        # Also when the address is already marked verified and only the pending action is left.
        user["requiredActions"] = ["VERIFY_EMAIL"]
        idp_init.ensure_user(admin, config, email="analyst@example.com", password=None)
        user = next(u for u in keycloak.users.values() if u["email"] == "analyst@example.com")
        assert user["requiredActions"] == []

    def test_add_user_for_an_account_in_order_writes_nothing(self, keycloak, config):
        _initialize(config)
        admin = idp_init.KeycloakAdmin(config)
        idp_init.ensure_user(admin, config, email="analyst@example.com", password="temporary-pass-1", temporary=True)
        keycloak.log.clear()
        idp_init.ensure_user(admin, config, email="analyst@example.com", password=None)
        assert keycloak.writes() == []


class TestLoginClientSpec:
    def test_the_launchpad_client_is_derived_from_the_console_origin(self):
        spec = idp_init.launchpad_login_client(LAUNCHPAD_ORIGIN)
        assert spec == idp_init.LoginClient(
            client_id="launchpad-web",
            redirect_uris=(LAUNCHPAD_CALLBACK,),
            post_logout_redirect_uris=(f"{LAUNCHPAD_ORIGIN}/",),
            backchannel_logout_uri=LAUNCHPAD_LOGOUT_NOTICE,
            audience="coa-mcp-delegated",
            access_token_lifespan_s=900,
            groups=True,
            # Two audiences, on purpose: the delegated one on every token (it travels into an agent's
            # runtime), the console's only on a token asked for by scope (it never leaves the console's host).
            optional_audiences=("coa-console",),
            # Eight idle hours like every login client; no maximum below the realm's, for the
            # console's /v1 access credentials (their seven days are the console's to enforce).
            session_max_lifespan_s=30 * 24 * 3600,
            # The console's own page: the "back" link on the provider's notice pages, nothing else.
            home_uri=f"{LAUNCHPAD_ORIGIN}/",
        )
        assert (idp_init.DELEGATED_AUDIENCE, idp_init.CONSOLE_AUDIENCE) == ("coa-mcp-delegated", "coa-console")

    @pytest.mark.parametrize(
        "origin",
        [
            "http://198.51.100.9:8443",
            "https://198.51.100.9:8443/",
            "https://198.51.100.9:8443/console",
            "198.51.100.9:8443",
            "https://",
            "",
        ],
    )
    def test_a_launchpad_origin_that_is_not_an_https_origin_is_refused(self, origin):
        with pytest.raises(ValueError, match="Launchpad origin"):
            idp_init.launchpad_login_client(origin)

    @pytest.mark.parametrize(
        "client_id",
        [
            "ab",
            "Reports",
            "reports web",
            "reports_web",
            "1reports",
            "r" * 41,
            "",
            "account",
            "account-console",
            "admin-cli",
            "broker",
            "realm-management",
            "security-admin-console",
            "coa-mcp-service-launchpad",
        ],
    )
    def test_a_client_id_that_is_malformed_or_taken_by_the_realm_is_refused(self, client_id):
        with pytest.raises(ValueError, match="clientId"):
            _spec(client_id=client_id)

    @pytest.mark.parametrize(
        "uri",
        [
            "http://198.51.100.20:8443/callback",
            "https://198.51.100.20:8443",
            "https://198.51.100.20:8443/*",
            "https://*.example.com/callback",
            "https://198.51.100.20:8443/callback?next=/",
            "https://198.51.100.20:8443/callback#fragment",
            "https://user@198.51.100.20:8443/callback",
            "https://198.51.100.20:8443/call back",
            "https://198.51.100.20:8443\\@evil.example/callback",
            "https:///callback",
            "//198.51.100.20:8443/callback",
            "custom-scheme://callback",
            "",
            "https://198.51.100.20:8443/" + "a" * 512,
        ],
    )
    def test_a_redirect_uri_that_is_not_an_exact_https_uri_is_refused(self, uri):
        with pytest.raises(ValueError, match="redirectUris"):
            _spec(redirect_uris=(uri,))
        with pytest.raises(ValueError, match="postLogoutRedirectUris"):
            _spec(post_logout_redirect_uris=(uri,))

    def test_the_logout_notice_address_is_an_exact_https_uri_too(self):
        assert _spec().backchannel_logout_uri is None
        assert _spec(backchannel_logout_uri="https://198.51.100.20:8443/logout").backchannel_logout_uri
        for uri in (
            "http://198.51.100.20:8443/logout",
            "https://198.51.100.20:8443",
            "https://198.51.100.20:8443/*",
            "https://198.51.100.20:8443/logout?x=1",
            "https://user@198.51.100.20:8443/logout",
            "",
            7,
        ):
            with pytest.raises(ValueError, match="backchannelLogoutUri"):
                _spec(backchannel_logout_uri=uri)
        document = {
            "clientId": "reports-web",
            "redirectUris": ["https://198.51.100.20:8443/callback"],
            "backchannelLogoutUri": "https://198.51.100.20:8443/logout",
        }
        spec = idp_init.login_client_from_document(document)
        assert spec.backchannel_logout_uri == "https://198.51.100.20:8443/logout"

    def test_a_client_needs_a_redirect_uri_and_may_not_repeat_or_pile_them_up(self):
        with pytest.raises(ValueError, match="at least one"):
            _spec(redirect_uris=())
        with pytest.raises(ValueError, match="twice"):
            _spec(redirect_uris=("https://h.example/cb", "https://h.example/cb"))
        with pytest.raises(ValueError, match="more than 10"):
            _spec(redirect_uris=tuple(f"https://h.example/cb{i}" for i in range(11)))

    @pytest.mark.parametrize(
        "audience",
        [
            # What COA's own verifiers accept: a token carrying one would pass as COA's.
            "coa-mcp-cli",
            "coa-mcp-service",
            "coa-mcp-service-launchpad",
            "account",
            "realm-management",
            # Its own id says nothing a verifier could tell apart from the ID token's audience.
            "reports-web",
            "Reports-Api",
            "a",
            "",
        ],
    )
    def test_an_audience_another_verifier_already_accepts_is_refused(self, audience):
        with pytest.raises(ValueError, match="audience"):
            _spec(audience=audience)

    @pytest.mark.parametrize("lifespan", [0, 59, 3601, -900, True, "900", 900.0, None])
    def test_a_lifetime_outside_one_minute_to_one_hour_is_refused(self, lifespan):
        with pytest.raises(ValueError, match="accessTokenLifespanSeconds"):
            _spec(access_token_lifespan_s=lifespan)

    def test_groups_is_a_plain_yes_or_no(self):
        with pytest.raises(ValueError, match="groups"):
            _spec(groups="true")

    def test_a_document_maps_onto_the_spec_and_defaults_to_no_audience_no_groups_fifteen_minutes(self):
        spec = idp_init.login_client_from_document(
            {"clientId": "reports-web", "redirectUris": ["https://198.51.100.20:8443/callback"]}
        )
        assert spec == idp_init.LoginClient(
            client_id="reports-web", redirect_uris=("https://198.51.100.20:8443/callback",)
        )
        assert (spec.audience, spec.groups, spec.access_token_lifespan_s) == (None, False, 900)

    @pytest.mark.parametrize(
        ("document", "message"),
        [
            ({"redirectUris": ["https://h.example/cb"]}, "clientId"),
            ({"clientId": 7, "redirectUris": ["https://h.example/cb"]}, "clientId"),
            ({"clientId": "reports-web"}, "at least one"),
            ({"clientId": "reports-web", "redirectUris": "https://h.example/cb"}, "list of URIs"),
            ({"clientId": "reports-web", "redirectUris": [{"uri": "https://h.example/cb"}]}, "list of URIs"),
            ({"clientId": "reports-web", "redirectUris": ["https://h.example/cb"], "publicClient": True}, "unknown"),
            ({"clientId": "reports-web", "redirectUris": ["https://h.example/cb"], "redirectUri": "x"}, "unknown"),
            ({"clientId": "reports-web", "redirectUris": ["https://h.example/cb"], "audience": ""}, "audience"),
        ],
    )
    def test_a_document_with_a_missing_mistyped_or_unknown_setting_is_refused(self, document, message):
        with pytest.raises(ValueError, match=message):
            idp_init.login_client_from_document(document)


class TestEnsureLoginClient:
    def test_it_is_a_confidential_code_flow_client_with_pkce_and_nothing_else(self, keycloak, config, admin):
        internal_id, created = idp_init.ensure_login_client(admin, config, _spec(groups=True))

        assert created is True
        client = keycloak.client("reports-web")
        assert client["id"] == internal_id
        assert client["enabled"] is True
        assert client["publicClient"] is False
        assert client["clientAuthenticatorType"] == "client-secret"
        assert client["standardFlowEnabled"] is True
        assert client["implicitFlowEnabled"] is False
        assert client["directAccessGrantsEnabled"] is False
        assert client["serviceAccountsEnabled"] is False
        assert client["fullScopeAllowed"] is False
        assert client["redirectUris"] == ["https://198.51.100.20:8443/callback"]
        assert client["webOrigins"] == []
        assert client["attributes"]["pkce.code.challenge.method"] == "S256"
        assert client["attributes"]["post.logout.redirect.uris"] == "https://198.51.100.20:8443/"
        assert client["attributes"]["access.token.lifespan"] == "900"
        assert client["attributes"][idp_init.LOGIN_CLIENT_MARKER] == "true"

    def test_the_audience_goes_into_the_access_token_only_and_groups_only_when_asked(self, keycloak, config, admin):
        idp_init.ensure_login_client(admin, config, _spec())
        mappers = _mappers(keycloak, "reports-web")
        assert sorted(mappers) == ["login-audience"]
        audience = mappers["login-audience"]
        assert audience["protocolMapper"] == "oidc-audience-mapper"
        assert audience["config"]["included.custom.audience"] == "reports-api"
        assert audience["config"]["access.token.claim"] == "true"
        assert audience["config"]["id.token.claim"] == "false"

        idp_init.ensure_login_client(admin, config, _spec(groups=True))
        mappers = _mappers(keycloak, "reports-web")
        assert sorted(mappers) == ["coa-groups", "console-group-paths", "login-audience"]
        assert mappers["coa-groups"]["protocolMapper"] == "oidc-group-membership-mapper"
        assert mappers["coa-groups"]["config"]["claim.name"] == "groups"
        assert mappers["coa-groups"]["config"]["full.path"] == "false"
        assert mappers["coa-groups"]["config"]["access.token.claim"] == "true"
        # The same memberships by full path, for the application itself to decide by: in the ID token
        # only, so what COA's verifiers read in an access token stays the bare names.
        paths = mappers["console-group-paths"]["config"]
        assert mappers["console-group-paths"]["protocolMapper"] == "oidc-group-membership-mapper"
        assert (paths["claim.name"], paths["full.path"]) == ("group_paths", "true")
        assert (paths["id.token.claim"], paths["access.token.claim"], paths["userinfo.token.claim"]) == (
            "true",
            "false",
            "false",
        )

    def test_no_scope_can_be_asked_for_and_roles_and_web_origins_are_not_defaults(self, keycloak, config, admin):
        idp_init.ensure_login_client(admin, config, _spec())
        assert _scope_names(keycloak, "reports-web", "optional") == []
        assert _scope_names(keycloak, "reports-web", "default") == ["acr", "basic", "email", "profile"]

    def test_running_it_again_changes_nothing_and_keeps_the_secret(self, keycloak, config, admin):
        internal_id, _created = idp_init.ensure_login_client(admin, config, _spec(groups=True))
        secret = idp_init.read_login_client_secret(admin, config, internal_id)
        before = json.dumps(
            [keycloak.client("reports-web"), _mappers(keycloak, "reports-web")], sort_keys=True, default=str
        )
        keycloak.log.clear()

        again_id, created = idp_init.ensure_login_client(admin, config, _spec(groups=True))

        assert (again_id, created) == (internal_id, False)
        after = json.dumps(
            [keycloak.client("reports-web"), _mappers(keycloak, "reports-web")], sort_keys=True, default=str
        )
        assert after == before
        assert idp_init.read_login_client_secret(admin, config, internal_id) == secret
        # Nothing is created or deleted the second time; what is written is the same state again.
        assert [(method, path) for method, path in keycloak.writes() if method in ("POST", "DELETE")] == []

    def test_an_update_replaces_what_the_spec_names_and_removes_what_it_no_longer_names(self, keycloak, config, admin):
        internal_id, _created = idp_init.ensure_login_client(admin, config, _spec(groups=True))
        secret = idp_init.read_login_client_secret(admin, config, internal_id)

        idp_init.ensure_login_client(
            admin,
            config,
            _spec(
                redirect_uris=("https://198.51.100.21:8443/callback",),
                post_logout_redirect_uris=(),
                audience=None,
                access_token_lifespan_s=300,
                groups=False,
            ),
        )

        client = keycloak.client("reports-web")
        assert client["redirectUris"] == ["https://198.51.100.21:8443/callback"]
        assert client["attributes"]["post.logout.redirect.uris"] == ""
        assert client["attributes"]["access.token.lifespan"] == "300"
        assert client["attributes"]["server.default"] == "kept"
        assert _mappers(keycloak, "reports-web") == {}
        assert idp_init.read_login_client_secret(admin, config, internal_id) == secret

    def test_the_logout_notice_is_registered_with_the_session_named_and_removed_when_no_longer_asked_for(
        self, keycloak, config, admin
    ):
        idp_init.ensure_login_client(admin, config, _spec())
        attributes = keycloak.client("reports-web")["attributes"]
        # No address, no notice: the attributes are empty, which the identity provider reads as absent.
        assert attributes["backchannel.logout.url"] == ""
        assert attributes["backchannel.logout.session.required"] == ""

        notice = "https://198.51.100.20:8443/api/logout-notice"
        idp_init.ensure_login_client(admin, config, _spec(backchannel_logout_uri=notice))
        attributes = keycloak.client("reports-web")["attributes"]
        assert attributes["backchannel.logout.url"] == notice
        assert attributes["backchannel.logout.session.required"] == "true"

        idp_init.ensure_login_client(admin, config, _spec())
        attributes = keycloak.client("reports-web")["attributes"]
        assert attributes["backchannel.logout.url"] == ""
        assert attributes["backchannel.logout.session.required"] == ""

    def test_drift_is_repaired(self, keycloak, config, admin):
        idp_init.ensure_login_client(admin, config, _spec())
        client = keycloak.client("reports-web")
        client.update(
            redirectUris=["https://attacker.example/*"],
            publicClient=True,
            directAccessGrantsEnabled=True,
            implicitFlowEnabled=True,
            webOrigins=["*"],
        )
        client["attributes"]["pkce.code.challenge.method"] = ""
        _mappers(keycloak, "reports-web")["login-audience"]["config"]["included.custom.audience"] = "coa-mcp-cli"
        keycloak.optional_scopes[client["id"]].append({"id": f"{client['id']}-offline", "name": "offline_access"})

        idp_init.ensure_login_client(admin, config, _spec())

        client = keycloak.client("reports-web")
        assert client["redirectUris"] == ["https://198.51.100.20:8443/callback"]
        assert client["publicClient"] is False
        assert client["directAccessGrantsEnabled"] is False
        assert client["implicitFlowEnabled"] is False
        assert client["webOrigins"] == []
        assert client["attributes"]["pkce.code.challenge.method"] == "S256"
        audience = _mappers(keycloak, "reports-web")["login-audience"]
        assert audience["config"]["included.custom.audience"] == "reports-api"
        assert audience["config"]["server.added"] == "true"
        assert _scope_names(keycloak, "reports-web", "optional") == []

    def test_a_client_this_module_did_not_create_is_never_taken_over(self, keycloak, config, admin):
        keycloak._add_client("platform", {"clientId": "reports-web", "enabled": True, "publicClient": True})
        before = dict(keycloak.client("reports-web"))
        keycloak.log.clear()

        with pytest.raises(ValueError, match="not a login client"):
            idp_init.ensure_login_client(admin, config, _spec())
        with pytest.raises(ValueError, match="not a login client"):
            idp_init.delete_login_client(admin, config, "reports-web")

        assert keycloak.writes() == []
        assert keycloak.client("reports-web") == before

    @pytest.mark.parametrize("client_id", ["coa-mcp-cli", "coa-idp-bootstrap"])
    def test_the_web_client_and_the_bootstrap_account_are_never_a_login_client(
        self, keycloak, config, admin, client_id
    ):
        web_before = dict(keycloak.client("coa-mcp-cli"))
        keycloak.log.clear()
        with pytest.raises(ValueError, match="reserved"):
            idp_init.ensure_login_client(admin, config, _spec(client_id=client_id))
        with pytest.raises(ValueError, match="reserved"):
            idp_init.delete_login_client(admin, config, client_id)
        assert keycloak.writes() == []
        assert keycloak.client("coa-mcp-cli") == web_before

    def test_the_audience_of_a_renamed_web_client_is_reserved_too(self, keycloak, config):
        renamed = dataclasses.replace(config, client_id="console-web")
        _initialize(renamed)
        admin = idp_init.KeycloakAdmin(renamed)
        with pytest.raises(ValueError, match="audience 'console-web' is reserved"):
            idp_init.ensure_login_client(admin, renamed, _spec(audience="console-web"))
        assert not [c for c in keycloak.clients.values() if c["clientId"] == "reports-web"]

    def test_delete_removes_the_client_and_reports_when_there_was_none(self, keycloak, config, admin):
        idp_init.ensure_login_client(admin, config, _spec())
        assert idp_init.delete_login_client(admin, config, "reports-web") is True
        assert not [c for c in keycloak.clients.values() if c["clientId"] == "reports-web"]
        assert idp_init.delete_login_client(admin, config, "reports-web") is False

    def test_rotation_replaces_the_secret(self, keycloak, config, admin):
        internal_id, _created = idp_init.ensure_login_client(admin, config, _spec())
        first = idp_init.read_login_client_secret(admin, config, internal_id)
        second = idp_init.rotate_login_client_secret(admin, config, internal_id)
        assert second != first
        assert idp_init.read_login_client_secret(admin, config, internal_id) == second


class TestOptionalAudience:
    """An audience a login client's back end gets only by asking for the scope of that name."""

    def _scope_mappers(self, keycloak, name):
        return {m["name"]: m for m in keycloak.scope_mappers[keycloak.scope(name)["id"]].values()}

    def test_it_is_a_scope_of_its_own_with_one_mapper_attached_as_optional_and_never_as_default(
        self, keycloak, config, admin
    ):
        idp_init.ensure_login_client(admin, config, _spec(optional_audiences=("reports-admin",)))

        scope = keycloak.scope("reports-admin")
        assert scope["protocol"] == "openid-connect"
        assert scope["attributes"][idp_init.LOGIN_SCOPE_MARKER] == "true"
        assert scope["attributes"]["include.in.token.scope"] == "true"
        # An application looks for the scope in the provider's metadata before it asks for it.
        assert scope["attributes"]["include.in.openid.provider.metadata"] == "true"
        mappers = self._scope_mappers(keycloak, "reports-admin")
        assert sorted(mappers) == ["login-audience"]
        assert mappers["login-audience"]["protocolMapper"] == "oidc-audience-mapper"
        assert mappers["login-audience"]["config"] == {
            "included.custom.audience": "reports-admin",
            "id.token.claim": "false",
            "access.token.claim": "true",
        }
        # Asked for or not at all: optional, and not among the defaults (it would be on every token).
        assert _scope_names(keycloak, "reports-web", "optional") == ["reports-admin"]
        assert _scope_names(keycloak, "reports-web", "default") == ["acr", "basic", "email", "profile"]
        # The client's own mapper is still the default audience alone.
        assert _mappers(keycloak, "reports-web")["login-audience"]["config"]["included.custom.audience"] == (
            "reports-api"
        )
        assert sorted(_mappers(keycloak, "reports-web")) == ["login-audience"]

    def test_the_consoles_client_gets_the_console_audience_this_way_and_the_delegated_one_by_default(
        self, keycloak, config
    ):
        shared = dataclasses.replace(config, login_clients=(idp_init.launchpad_login_client(LAUNCHPAD_ORIGIN),))
        _initialize(shared)
        assert _scope_names(keycloak, "launchpad-web", "optional") == ["coa-console"]
        assert self._scope_mappers(keycloak, "coa-console")["login-audience"]["config"]["included.custom.audience"] == (
            "coa-console"
        )
        own = _mappers(keycloak, "launchpad-web")
        assert own["login-audience"]["config"]["included.custom.audience"] == "coa-mcp-delegated"
        assert sorted(own) == ["coa-groups", "console-group-paths", "login-audience"]
        # No other client of the realm can ask for it.
        others = [
            c["clientId"]
            for c in keycloak.clients.values()
            if c["realm"] == "platform"
            and c["clientId"] != "launchpad-web"
            and any(
                x["name"] == "coa-console" for x in keycloak.optional_scopes[c["id"]] + keycloak.default_scopes[c["id"]]
            )
        ]
        assert others == []

    def test_a_second_run_creates_nothing_and_attaches_nothing(self, keycloak, config, admin):
        spec = _spec(optional_audiences=("reports-admin",))
        idp_init.ensure_login_client(admin, config, spec)
        scope_id = keycloak.scope("reports-admin")["id"]
        keycloak.log.clear()
        idp_init.ensure_login_client(admin, config, spec)
        writes = keycloak.writes()
        assert ("POST", "/platform/client-scopes") not in writes
        assert not [w for w in writes if "optional-client-scopes" in w[1]]
        assert keycloak.scope("reports-admin")["id"] == scope_id
        assert len(keycloak.scope_mappers[scope_id]) == 1

    def test_an_audience_the_spec_no_longer_names_can_no_longer_be_asked_for(self, keycloak, config, admin):
        idp_init.ensure_login_client(admin, config, _spec(optional_audiences=("reports-admin", "reports-export")))
        assert _scope_names(keycloak, "reports-web", "optional") == ["reports-admin", "reports-export"]
        idp_init.ensure_login_client(admin, config, _spec(optional_audiences=("reports-export",)))
        assert _scope_names(keycloak, "reports-web", "optional") == ["reports-export"]
        idp_init.ensure_login_client(admin, config, _spec())
        assert _scope_names(keycloak, "reports-web", "optional") == []

    def test_a_scope_somebody_attached_by_hand_is_taken_away_and_offline_access_stays_out(
        self, keycloak, config, admin
    ):
        spec = _spec(optional_audiences=("reports-admin",))
        idp_init.ensure_login_client(admin, config, spec)
        client = keycloak.client("reports-web")
        keycloak.optional_scopes[client["id"]] += [{"id": "x", "name": "offline_access"}, {"id": "y", "name": "roles"}]
        keycloak.default_scopes[client["id"]].append(
            {"id": keycloak.scope("reports-admin")["id"], "name": "reports-admin"}
        )
        idp_init.ensure_login_client(admin, config, spec)
        assert _scope_names(keycloak, "reports-web", "optional") == ["reports-admin"]
        assert _scope_names(keycloak, "reports-web", "default") == ["acr", "basic", "email", "profile"]

    def test_the_scopes_mapper_is_put_back_and_a_mapper_added_to_it_is_removed(self, keycloak, config, admin):
        spec = _spec(optional_audiences=("reports-admin",))
        idp_init.ensure_login_client(admin, config, spec)
        scope_id = keycloak.scope("reports-admin")["id"]
        (mapper,) = keycloak.scope_mappers[scope_id].values()
        mapper["config"]["included.custom.audience"] = "coa-console"
        mapper["config"]["id.token.claim"] = "true"
        keycloak.scope_mappers[scope_id]["extra"] = {
            "id": "extra",
            "name": "another-audience",
            "protocolMapper": "oidc-audience-mapper",
            "config": {"included.custom.audience": "coa-mcp-service", "access.token.claim": "true"},
        }
        idp_init.ensure_login_client(admin, config, spec)
        mappers = self._scope_mappers(keycloak, "reports-admin")
        assert sorted(mappers) == ["login-audience"]
        assert mappers["login-audience"]["config"]["included.custom.audience"] == "reports-admin"
        assert mappers["login-audience"]["config"]["id.token.claim"] == "false"

    def test_a_scope_of_that_name_that_is_not_ours_is_not_taken_over(self, keycloak, config, admin):
        keycloak.scopes["foreign"] = {"id": "foreign", "name": "reports-admin", "realm": "platform", "attributes": {}}
        keycloak.scope_mappers["foreign"] = {}
        with pytest.raises(ValueError, match="not one of ours"):
            idp_init.ensure_login_client(admin, config, _spec(optional_audiences=("reports-admin",)))
        assert keycloak.scope_mappers["foreign"] == {}

    @pytest.mark.parametrize(
        ("optional", "message"),
        [
            (("coa-web",), "reserved"),
            (("coa-mcp-cli",), "reserved"),
            (("coa-mcp-service",), "reserved"),
            (("coa-mcp-service-launchpad",), "reserved"),
            (("account",), "reserved"),
            (("reports-web",), "reserved"),  # the client's own id
            (("reports-api",), "default audience"),
            (("offline_access",), "optional audience must be"),  # not even a name an audience may have
            (("roles",), "provider's own scopes"),
            (("email",), "provider's own scopes"),
            (("reports-admin", "reports-admin"), "twice"),
            (("a1x", "a2x", "a3x", "a4x", "a5x"), "at most 4"),
            (("Reports Admin",), "optional audience"),
            (["reports-admin"], "at most 4"),  # a list is not the tuple the spec holds
        ],
    )
    def test_an_optional_audience_that_would_pass_for_something_else_is_refused(self, optional, message):
        with pytest.raises(ValueError, match=message):
            _spec(optional_audiences=optional)

    def test_the_document_names_them_and_a_rotation_keeps_them(self, login, keycloak, secrets_manager):  # noqa: F811
        response = login.handler({**ENSURE, "optionalAudiences": ["reports-admin"]}, None)
        assert response["optionalAudiences"] == ["reports-admin"]
        assert json.loads(secrets_manager.values[REPORTS_SECRET])["optionalAudiences"] == ["reports-admin"]
        login.handler({"action": "rotate-login-client", "clientId": "reports-web"}, None)
        stored = json.loads(secrets_manager.values[REPORTS_SECRET])
        assert stored["optionalAudiences"] == ["reports-admin"] and stored["audience"] == "reports-api"

    @pytest.mark.parametrize("value", ["reports-admin", [1], {"a": 1}])
    def test_the_documents_value_is_a_list_of_names(self, value):
        with pytest.raises(ValueError, match="optionalAudiences must be a list of names"):
            idp_init.login_client_from_document(
                {
                    "clientId": "reports-web",
                    "redirectUris": ["https://198.51.100.20:8443/callback"],
                    "optionalAudiences": value,
                }
            )


class TestInitializeWithTheLaunchpadConsole:
    @pytest.fixture()
    def shared(self, config):
        return dataclasses.replace(config, login_clients=(idp_init.launchpad_login_client(LAUNCHPAD_ORIGIN),))

    def test_the_first_run_creates_the_launchpad_client_next_to_the_web_client(self, keycloak, shared):
        summary = _initialize(shared)

        assert summary["loginClients"] == ["launchpad-web"]
        client = keycloak.client("launchpad-web")
        assert client["publicClient"] is False
        assert client["redirectUris"] == [LAUNCHPAD_CALLBACK]
        assert client["attributes"]["post.logout.redirect.uris"] == f"{LAUNCHPAD_ORIGIN}/"
        assert client["attributes"]["access.token.lifespan"] == "900"
        # The console's back end is told when a session of one of its users ends at the identity provider.
        assert client["attributes"]["backchannel.logout.url"] == LAUNCHPAD_LOGOUT_NOTICE
        assert client["attributes"]["backchannel.logout.session.required"] == "true"
        mappers = _mappers(keycloak, "launchpad-web")
        assert mappers["login-audience"]["config"]["included.custom.audience"] == "coa-mcp-delegated"
        assert "coa-groups" in mappers
        # The public client is untouched: its own redirect URIs, public, no audience mapper.
        public = keycloak.client("coa-mcp-cli")
        assert public["publicClient"] is True
        assert public["redirectUris"] == shared.redirect_uris
        assert LAUNCHPAD_CALLBACK not in public["redirectUris"]
        assert sorted(_mappers(keycloak, "coa-mcp-cli")) == ["coa-groups"]

    def test_it_stays_enabled_through_the_hardening_and_the_second_run_creates_nothing(self, keycloak, shared):
        _initialize(shared)
        keycloak.log.clear()

        summary = _initialize(shared)

        assert summary["realmCreated"] is False
        assert [(method, path) for method, path in keycloak.writes() if method in ("POST", "DELETE")] == []
        enabled = sorted(c["clientId"] for c in keycloak.clients.values() if c["realm"] == "platform" and c["enabled"])
        assert enabled == ["account", "account-console", "coa-mcp-cli", "launchpad-web", "realm-management"]
        client = keycloak.client("launchpad-web")
        assert client["standardFlowEnabled"] is True
        assert client["directAccessGrantsEnabled"] is False

    def test_a_console_that_moved_gets_its_new_callback_and_loses_the_old_one(self, keycloak, shared, config):
        _initialize(shared)
        moved = dataclasses.replace(
            config, login_clients=(idp_init.launchpad_login_client("https://198.51.100.99:8443"),)
        )
        _initialize(moved)
        client = keycloak.client("launchpad-web")
        assert client["redirectUris"] == ["https://198.51.100.99:8443/api/auth/oidc/callback"]
        moved_notice = "https://198.51.100.99:8443/api/auth/oidc/backchannel-logout"
        assert client["attributes"]["backchannel.logout.url"] == moved_notice

    def test_a_client_an_operator_added_survives_the_run_and_keeps_no_direct_grant(self, keycloak, shared):
        _initialize(shared)
        admin = idp_init.KeycloakAdmin(shared)
        idp_init.ensure_login_client(admin, shared, _spec())
        keycloak.client("reports-web")["directAccessGrantsEnabled"] = True

        _initialize(shared)

        client = keycloak.client("reports-web")
        assert client["enabled"] is True
        assert client["standardFlowEnabled"] is True
        assert client["directAccessGrantsEnabled"] is False
        assert client["redirectUris"] == ["https://198.51.100.20:8443/callback"]

    def test_declaring_one_client_twice_is_refused(self, config):
        spec = idp_init.launchpad_login_client(LAUNCHPAD_ORIGIN)
        with pytest.raises(ValueError, match="twice"):
            dataclasses.replace(config, login_clients=(spec, spec))

    def test_the_environment_declares_it(self):
        env = {
            "IDP_BASE_URL": "http://idp.internal:8080/idp",
            "IDP_ENTRY_ORIGIN": ENTRY_ORIGIN,
            "IDP_BOOTSTRAP_CLIENT_ID": "boot",
            "IDP_BOOTSTRAP_CLIENT_SECRET": "s",
        }
        assert idp_init.config_from_env(env).login_clients == ()
        assert idp_init.config_from_env({**env, "IDP_LAUNCHPAD_ORIGIN": " "}).login_clients == ()
        declared = idp_init.config_from_env({**env, "IDP_LAUNCHPAD_ORIGIN": LAUNCHPAD_ORIGIN})
        assert declared.login_clients == (idp_init.launchpad_login_client(LAUNCHPAD_ORIGIN),)
        renamed = idp_init.config_from_env(
            {**env, "IDP_LAUNCHPAD_ORIGIN": LAUNCHPAD_ORIGIN, "IDP_LAUNCHPAD_CLIENT_ID": "console-next"}
        )
        assert [spec.client_id for spec in renamed.login_clients] == ["console-next"]
        with pytest.raises(ValueError, match="Launchpad origin"):
            idp_init.config_from_env({**env, "IDP_LAUNCHPAD_ORIGIN": "http://198.51.100.9:8443"})


# ── the Lambda: deployment and operator actions ──────────────────────────────


@pytest.fixture()
def login(handler_module, monkeypatch):  # noqa: F811 - the fixture imported above
    """The handler with a prefix for login clients' credentials; the realm is initialized."""
    monkeypatch.setenv("IDP_LOGIN_SECRET_PREFIX", LOGIN_SECRET_PREFIX)
    handler_module.handler({"action": "initialize"}, None)
    return handler_module


ENSURE = {
    "action": "ensure-login-client",
    "clientId": "reports-web",
    "redirectUris": ["https://198.51.100.20:8443/callback"],
    "postLogoutRedirectUris": ["https://198.51.100.20:8443/"],
    "audience": "reports-api",
}
REPORTS_SECRET = f"{LOGIN_SECRET_PREFIX}reports-web"


class TestDeploymentDeclaresTheLaunchpadClient:
    @pytest.fixture()
    def deployed(self, handler_module, monkeypatch):  # noqa: F811
        monkeypatch.setenv("IDP_LOGIN_SECRET_PREFIX", LOGIN_SECRET_PREFIX)
        monkeypatch.setenv("IDP_LAUNCHPAD_CLIENT_ID", "launchpad-web")
        monkeypatch.setenv("IDP_LAUNCHPAD_ORIGIN", LAUNCHPAD_ORIGIN)
        return handler_module

    def test_create_makes_the_client_and_stores_what_the_console_needs_to_sign_users_in(
        self,
        deployed,
        keycloak,
        secrets_manager,  # noqa: F811
        caplog,
    ):
        with caplog.at_level(logging.INFO):
            deployed.handler(_cfn("Create"), None)

        assert [r["Status"] for r in deployed.sent] == ["SUCCESS"]
        client = keycloak.client("launchpad-web")
        stored = json.loads(secrets_manager.values[LAUNCHPAD_SECRET])
        assert stored == {
            "clientId": "launchpad-web",
            "clientSecret": keycloak.client_secrets[client["id"]],
            "issuer": f"{ENTRY_ORIGIN}/idp/realms/platform",
            "redirectUris": [LAUNCHPAD_CALLBACK],
            "postLogoutRedirectUris": [f"{LAUNCHPAD_ORIGIN}/"],
            "backchannelLogoutUri": LAUNCHPAD_LOGOUT_NOTICE,
            "audience": "coa-mcp-delegated",
            # What the console may ask for by scope; it reads this before it adds the scope to a sign-in.
            "optionalAudiences": ["coa-console"],
            "accessTokenLifespanSeconds": 900,
        }
        # The secret is in Secrets Manager and nowhere else: not in what CloudFormation gets, not in the log.
        assert stored["clientSecret"] not in json.dumps(deployed.sent) + caplog.text
        assert LAUNCHPAD_SECRET in caplog.text
        assert sorted(deployed.sent[0]["Data"]) == ["AdminGroup", "ClientId", "GroupClaim", "Issuer"]

    def test_an_update_keeps_the_secret_and_follows_a_console_that_moved(
        self,
        deployed,
        keycloak,
        secrets_manager,  # noqa: F811
        monkeypatch,
    ):
        deployed.handler(_cfn("Create"), None)
        before = json.loads(secrets_manager.values[LAUNCHPAD_SECRET])

        monkeypatch.setenv("IDP_LAUNCHPAD_ORIGIN", "https://198.51.100.99:8443")
        deployed.handler(_cfn("Update", PhysicalResourceId="coa-idp-init-platform"), None)

        after = json.loads(secrets_manager.values[LAUNCHPAD_SECRET])
        assert after["clientSecret"] == before["clientSecret"]
        assert after["redirectUris"] == ["https://198.51.100.99:8443/api/auth/oidc/callback"]
        assert keycloak.client("launchpad-web")["redirectUris"] == after["redirectUris"]

    def test_without_a_place_for_the_credentials_nothing_is_created(
        self,
        deployed,
        keycloak,
        secrets_manager,  # noqa: F811
        monkeypatch,
    ):
        monkeypatch.delenv("IDP_LOGIN_SECRET_PREFIX")
        deployed.handler(_cfn("Create"), None)

        assert [r["Status"] for r in deployed.sent] == ["FAILED"]
        assert "IDP_LOGIN_SECRET_PREFIX is not configured" in deployed.sent[0]["Reason"]
        assert "platform" not in keycloak.realms
        assert not [name for name in secrets_manager.values if name.startswith(LOGIN_SECRET_PREFIX)]

    def test_the_declared_client_is_changed_by_deploying_not_by_an_operator(
        self,
        deployed,
        keycloak,
        secrets_manager,  # noqa: F811
    ):
        deployed.handler(_cfn("Create"), None)
        client_before = dict(keycloak.client("launchpad-web"))
        secret_before = secrets_manager.values[LAUNCHPAD_SECRET]

        with pytest.raises(ValueError, match="declared by the deployment"):
            deployed.handler(
                {
                    "action": "ensure-login-client",
                    "clientId": "launchpad-web",
                    "redirectUris": ["https://attacker.example/callback"],
                },
                None,
            )
        with pytest.raises(ValueError, match="declared by the deployment"):
            deployed.handler({"action": "delete-login-client", "clientId": "launchpad-web"}, None)

        assert keycloak.client("launchpad-web") == client_before
        assert secrets_manager.values[LAUNCHPAD_SECRET] == secret_before

    def test_its_secret_can_be_rotated_and_the_stored_settings_stay(
        self,
        deployed,
        keycloak,
        secrets_manager,  # noqa: F811
    ):
        deployed.handler(_cfn("Create"), None)
        before = json.loads(secrets_manager.values[LAUNCHPAD_SECRET])

        response = deployed.handler({"action": "rotate-login-client", "clientId": "launchpad-web"}, None)

        assert response == {"clientId": "launchpad-web", "rotated": True, "credentialsSecretName": LAUNCHPAD_SECRET}
        after = json.loads(secrets_manager.values[LAUNCHPAD_SECRET])
        assert after["clientSecret"] != before["clientSecret"]
        assert after["clientSecret"] == keycloak.client_secrets[keycloak.client("launchpad-web")["id"]]
        assert {**after, "clientSecret": None} == {**before, "clientSecret": None}


class TestLoginClientActions:
    def test_ensure_creates_the_client_and_returns_the_secrets_name_never_the_secret(
        self,
        login,
        keycloak,
        secrets_manager,  # noqa: F811
        caplog,
    ):
        with caplog.at_level(logging.INFO):
            response = login.handler(dict(ENSURE), None)

        assert response == {
            "clientId": "reports-web",
            "redirectUris": ["https://198.51.100.20:8443/callback"],
            "postLogoutRedirectUris": ["https://198.51.100.20:8443/"],
            "backchannelLogoutUri": None,
            "audience": "reports-api",
            "accessTokenLifespanSeconds": 900,
            "groups": False,
            "optionalAudiences": [],
            "created": True,
            "issuer": f"{ENTRY_ORIGIN}/idp/realms/platform",
            "credentialsSecretName": REPORTS_SECRET,
        }
        stored = json.loads(secrets_manager.values[REPORTS_SECRET])
        client = keycloak.client("reports-web")
        assert stored["clientSecret"] == keycloak.client_secrets[client["id"]]
        assert stored["issuer"] == response["issuer"]
        assert stored["audience"] == "reports-api"
        assert stored["clientSecret"] not in json.dumps(response) + caplog.text

    def test_ensure_again_updates_the_client_and_keeps_the_secret(
        self,
        login,
        keycloak,
        secrets_manager,  # noqa: F811
    ):
        login.handler(dict(ENSURE), None)
        before = json.loads(secrets_manager.values[REPORTS_SECRET])

        response = login.handler(
            {**ENSURE, "redirectUris": ["https://198.51.100.21:8443/callback"], "groups": True}, None
        )

        assert response["created"] is False
        assert response["groups"] is True
        after = json.loads(secrets_manager.values[REPORTS_SECRET])
        assert after["clientSecret"] == before["clientSecret"]
        assert after["redirectUris"] == ["https://198.51.100.21:8443/callback"]
        assert keycloak.client("reports-web")["redirectUris"] == ["https://198.51.100.21:8443/callback"]
        assert sorted(_mappers(keycloak, "reports-web")) == ["coa-groups", "console-group-paths", "login-audience"]

    @pytest.mark.parametrize(
        ("change", "message"),
        [
            ({"clientId": "coa-mcp-cli"}, "reserved"),
            ({"clientId": "account"}, "reserved"),
            ({"clientId": "coa-mcp-service-launchpad"}, "reserved"),
            ({"redirectUris": ["http://198.51.100.20:8443/callback"]}, "redirectUris"),
            ({"redirectUris": ["https://198.51.100.20:8443/*"]}, "redirectUris"),
            ({"audience": "coa-mcp-cli"}, "audience"),
            ({"audience": "coa-mcp-service"}, "audience"),
            ({"accessTokenLifespanSeconds": 86400}, "accessTokenLifespanSeconds"),
            ({"publicClient": True}, "unknown"),
        ],
    )
    def test_a_refused_request_changes_nothing(
        self,
        login,
        keycloak,
        secrets_manager,  # noqa: F811
        change,
        message,
    ):
        clients_before = json.dumps(keycloak.clients, sort_keys=True, default=str)
        secrets_before = dict(secrets_manager.values)
        keycloak.log.clear()

        with pytest.raises(ValueError, match=message):
            login.handler({**ENSURE, **change}, None)

        assert keycloak.writes() == []
        assert json.dumps(keycloak.clients, sort_keys=True, default=str) == clients_before
        assert secrets_manager.values == secrets_before

    def test_ensure_needs_a_place_for_the_credentials_before_it_creates_anything(self, login, keycloak, monkeypatch):
        monkeypatch.delenv("IDP_LOGIN_SECRET_PREFIX")
        with pytest.raises(ValueError, match="IDP_LOGIN_SECRET_PREFIX is not configured"):
            login.handler(dict(ENSURE), None)
        assert not [c for c in keycloak.clients.values() if c["clientId"] == "reports-web"]

    def test_rotate_stores_a_new_secret_with_the_clients_settings(
        self,
        login,
        keycloak,
        secrets_manager,  # noqa: F811
        caplog,
    ):
        login.handler({**ENSURE, "groups": True, "accessTokenLifespanSeconds": 600}, None)
        before = json.loads(secrets_manager.values[REPORTS_SECRET])

        with caplog.at_level(logging.INFO):
            response = login.handler({"action": "rotate-login-client", "clientId": "reports-web"}, None)

        assert response == {"clientId": "reports-web", "rotated": True, "credentialsSecretName": REPORTS_SECRET}
        after = json.loads(secrets_manager.values[REPORTS_SECRET])
        assert after["clientSecret"] != before["clientSecret"]
        assert {**after, "clientSecret": None} == {**before, "clientSecret": None}
        assert after["accessTokenLifespanSeconds"] == 600
        assert after["clientSecret"] not in json.dumps(response) + caplog.text

    def test_rotate_and_delete_refuse_what_is_not_a_login_client(
        self,
        login,
        keycloak,
        secrets_manager,  # noqa: F811
    ):
        with pytest.raises(ValueError, match="no login client named 'reports-web'"):
            login.handler({"action": "rotate-login-client", "clientId": "reports-web"}, None)
        for client_id in ("coa-mcp-cli", "coa-idp-bootstrap"):
            with pytest.raises(ValueError, match="reserved"):
                login.handler({"action": "rotate-login-client", "clientId": client_id}, None)
            with pytest.raises(ValueError, match="reserved"):
                login.handler({"action": "delete-login-client", "clientId": client_id}, None)
        with pytest.raises(ValueError, match="reserved"):
            login.handler({"action": "delete-login-client", "clientId": "account"}, None)
        with pytest.raises(ValueError, match="clientId is required"):
            login.handler({"action": "delete-login-client"}, None)
        assert keycloak.client("coa-mcp-cli")["enabled"] is True
        assert keycloak.client("account")["enabled"] is True
        assert secrets_manager.deleted == []

    def test_delete_removes_the_client_and_its_secret(
        self,
        login,
        keycloak,
        secrets_manager,  # noqa: F811
    ):
        login.handler(dict(ENSURE), None)

        response = login.handler({"action": "delete-login-client", "clientId": "reports-web"}, None)

        assert response == {"clientId": "reports-web", "deleted": True}
        assert not [c for c in keycloak.clients.values() if c["clientId"] == "reports-web"]
        assert REPORTS_SECRET not in secrets_manager.values
        again = login.handler({"action": "delete-login-client", "clientId": "reports-web"}, None)
        assert again == {"clientId": "reports-web", "deleted": False}

    def test_an_unknown_action_names_the_login_client_actions(self, login):
        with pytest.raises(ValueError, match="ensure-/rotate-/delete-login-client"):
            login.handler({"action": "add-login-client"}, None)


class TestServiceIdentitiesAreUntouched:
    """Login clients are a second kind of client; the service identity's client, secret and switch stay as they were."""

    def test_a_service_identity_is_the_same_before_and_after_login_clients_come_and_go(
        self,
        service,  # noqa: F811
        keycloak,
        secrets_manager,  # noqa: F811
        monkeypatch,
    ):
        monkeypatch.setenv("IDP_LOGIN_SECRET_PREFIX", LOGIN_SECRET_PREFIX)
        added = service.handler({"action": "add-service-identity", "name": "launchpad"}, None)

        def snapshot() -> str:
            client = keycloak.client("coa-mcp-service-launchpad")
            return json.dumps(
                {
                    "client": client,
                    "mappers": keycloak.mappers[client["id"]],
                    "defaultScopes": keycloak.default_scopes[client["id"]],
                    "optionalScopes": keycloak.optional_scopes[client["id"]],
                    "secret": secrets_manager.values[SERVICE_SECRET],
                    "control": service.table.items.get((RATE_TABLE, f"SERVICE#{added['principal']}", "CONTROL")),
                },
                sort_keys=True,
                default=str,
            )

        before = snapshot()

        monkeypatch.setenv("IDP_LAUNCHPAD_ORIGIN", LAUNCHPAD_ORIGIN)
        service.handler({"action": "initialize"}, None)
        service.handler(dict(ENSURE), None)
        service.handler({"action": "rotate-login-client", "clientId": "reports-web"}, None)
        service.handler({"action": "delete-login-client", "clientId": "reports-web"}, None)
        service.handler({"action": "initialize"}, None)

        assert snapshot() == before
        client = keycloak.client("coa-mcp-service-launchpad")
        assert client["enabled"] is False
        assert client["standardFlowEnabled"] is False
        assert client["serviceAccountsEnabled"] is True
        assert client["attributes"]["access.token.lifespan"] == "300"
        (mapper,) = keycloak.mappers[client["id"]].values()
        assert mapper["config"]["included.custom.audience"] == "coa-mcp-service"
        again = service.handler({"action": "add-service-identity", "name": "launchpad"}, None)
        assert again["principal"] == added["principal"]

    @pytest.mark.parametrize("client_id", ["coa-mcp-service-launchpad", "coa-mcp-service-other"])
    def test_no_login_client_action_reaches_a_service_identitys_client(
        self,
        service,  # noqa: F811
        keycloak,
        monkeypatch,
        client_id,
    ):
        monkeypatch.setenv("IDP_LOGIN_SECRET_PREFIX", LOGIN_SECRET_PREFIX)
        service.handler({"action": "add-service-identity", "name": "launchpad"}, None)
        before = dict(keycloak.client("coa-mcp-service-launchpad"))
        keycloak.log.clear()
        for request in (
            {"action": "rotate-login-client", "clientId": client_id},
            {"action": "delete-login-client", "clientId": client_id},
            {**ENSURE, "clientId": client_id},
        ):
            with pytest.raises(ValueError, match="reserved"):
                service.handler(request, None)
        assert keycloak.writes() == []
        assert keycloak.client("coa-mcp-service-launchpad") == before
