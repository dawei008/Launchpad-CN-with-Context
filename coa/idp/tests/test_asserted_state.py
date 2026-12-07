# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""What every run of the initializer puts back, whatever somebody changed in between.

The realm and the clients are updated by naming settings, and a setting that is not
named stays as it is. So the ones that would loosen sign-in are named: the brute-force
protection of the users' realm with its limits,
and for every client this module manages the properties, attributes and protocol
mappers a client could be loosened with.
"""

from __future__ import annotations

import copy
import uuid
from typing import Any

import idp_init
import pytest

from .conftest import BOOTSTRAP_ID, BOOTSTRAP_SECRET

ADMIN_EMAIL = "admin@example.com"
ADMIN_PASSWORD = "first-admin-password"  # noqa: S105 - test fixture value
LAUNCHPAD_ORIGIN = "https://198.51.100.8:8443"


def _initialize(config: idp_init.IdpConfig) -> dict[str, Any]:
    return idp_init.initialize(config, admin_email=ADMIN_EMAIL, admin_password=ADMIN_PASSWORD)


# ── the users' realm locks an account after wrong passwords, for a while ──

BRUTE_FORCE = {
    "bruteForceProtected": True,
    "permanentLockout": False,
    "failureFactor": 30,
    "waitIncrementSeconds": 60,
    "maxFailureWaitSeconds": 900,
}


class TestBruteForceProtection:
    def test_the_users_realm_is_created_with_it_and_with_stated_limits(self, keycloak, config):
        _initialize(config)
        realm = keycloak.realms["platform"]
        assert {key: realm.get(key) for key in BRUTE_FORCE} == BRUTE_FORCE
        # Stated in the settings, not left to the server's defaults.
        assert {key: idp_init.realm_settings(config).get(key) for key in BRUTE_FORCE} == BRUTE_FORCE

    def test_the_lock_is_temporary_and_at_most_a_quarter_of_an_hour(self):
        assert idp_init.BRUTE_FORCE_MAX_WAIT_S == 900
        assert idp_init.BRUTE_FORCE_WAIT_INCREMENT_S <= idp_init.BRUTE_FORCE_MAX_WAIT_S
        assert 5 <= idp_init.BRUTE_FORCE_FAILURES <= 30

    @pytest.mark.parametrize(
        ("setting", "loosened"),
        [
            ("bruteForceProtected", False),  # no protection at all
            ("permanentLockout", True),  # a stranger could lock a person out for good
            ("failureFactor", 1_000_000),  # a count nobody reaches
            ("maxFailureWaitSeconds", 0),  # a lock that ends at once
            ("waitIncrementSeconds", 0),
        ],
    )
    def test_a_run_puts_it_back(self, keycloak, config, setting, loosened):
        _initialize(config)
        keycloak.realms["platform"][setting] = loosened
        _initialize(config)
        assert keycloak.realms["platform"][setting] == BRUTE_FORCE[setting]

    def test_the_administration_realm_keeps_its_own(self, keycloak, config):
        _initialize(config)
        assert keycloak.realms["master"]["bruteForceProtected"] is True


# ── an existing client is brought back to what this module means it to be ──


def _managed_clients(keycloak, config) -> dict[str, tuple[dict[str, Any], dict[str, Any]]]:
    """client id -> (the client as the fake holds it, its desired settings), after one more run."""
    spec = idp_init.launchpad_login_client(LAUNCHPAD_ORIGIN)
    return {
        "coa-mcp-cli": (keycloak.client("coa-mcp-cli"), idp_init.client_settings(config)),
        "launchpad-web": (keycloak.client("launchpad-web"), idp_init.login_client_settings(spec)),
        "coa-mcp-service-launchpad": (
            keycloak.client("coa-mcp-service-launchpad"),
            idp_init.service_client_settings("launchpad"),
        ),
    }


@pytest.fixture()
def shared(keycloak, config):
    """A deployment with the three kinds of client: the public client, a login client, a service identity."""
    import dataclasses

    declared = dataclasses.replace(config, login_clients=(idp_init.launchpad_login_client(LAUNCHPAD_ORIGIN),))
    _initialize(declared)
    idp_init.ensure_service_client(idp_init.KeycloakAdmin(declared), declared, "launchpad")
    return declared


CLIENT_IDS = ["coa-mcp-cli", "launchpad-web", "coa-mcp-service-launchpad"]

# property -> what somebody could set it to
LOOSENED_PROPERTIES: dict[str, Any] = {
    "bearerOnly": True,
    "authorizationServicesEnabled": True,
    "frontchannelLogout": True,
    "surrogateAuthRequired": True,
    "rootUrl": "https://attacker.example",
    "baseUrl": "https://attacker.example/app",
    "adminUrl": "https://attacker.example/admin",
    "authenticationFlowBindingOverrides": {"browser": "a-flow-without-a-password"},
    "implicitFlowEnabled": True,
    "directAccessGrantsEnabled": True,
    "fullScopeAllowed": True,
    "consentRequired": True,
    "redirectUris": ["*"],
    "webOrigins": ["*"],
}
LOOSENED_ATTRIBUTES: dict[str, str] = {
    "oauth2.device.authorization.grant.enabled": "true",
    "oidc.ciba.grant.enabled": "true",
    "standard.token.exchange.enabled": "true",
    "frontchannel.logout.url": "https://attacker.example/logout",
    "client.session.idle.timeout": "31536000",
    "client.session.max.lifespan": "31536000",
    "client.offline.session.idle.timeout": "31536000",
    "client.offline.session.max.lifespan": "31536000",
    "access.token.lifespan": "31536000",
}


class TestExistingClientsAreBroughtBack:
    @pytest.mark.parametrize("settings", ["client_settings", "service_client_settings", "login_client_settings"])
    def test_every_kind_of_client_names_what_no_client_uses(self, config, settings):
        desired = {
            "client_settings": lambda: idp_init.client_settings(config),
            "service_client_settings": lambda: idp_init.service_client_settings("launchpad"),
            "login_client_settings": lambda: idp_init.login_client_settings(
                idp_init.launchpad_login_client(LAUNCHPAD_ORIGIN)
            ),
        }[settings]()
        # The one exception: the console's client names the console's own page, which the provider
        # shows as the "back" link on its notice pages (LoginClient.home_uri). No other client has one.
        own_page = {"baseUrl": f"{LAUNCHPAD_ORIGIN}/"} if settings == "login_client_settings" else {}
        for key, value in {**idp_init.CLIENT_NEVER, **own_page}.items():
            assert desired[key] == value, key
        # A login client pins its own session: its back end's refresh token is dead after
        # eight unused hours, whatever the realm allows. The console's client may renew one
        # for as long as the realm lets a session last (its /v1 access credentials: their
        # seven days are the console's to enforce); every other client leaves the realm's
        # in place.
        pinned = (
            {"client.session.idle.timeout": "28800", "client.session.max.lifespan": "2592000"}
            if settings == "login_client_settings"
            else {}
        )
        for key, value in idp_init.CLIENT_ATTRIBUTES_NEVER.items():
            assert desired["attributes"][key] == pinned.get(key, value), key
        assert idp_init.LOGIN_SESSION_S == 8 * 3600 < idp_init.SSO_SESSION_IDLE_S
        # not a number of its own: a maximum counted from the first sign-in of a provider
        # session would end a credential confirmed later in that session before its time
        assert idp_init.LAUNCHPAD_SESSION_MAX_S == idp_init.SSO_SESSION_MAX_S == 30 * 24 * 3600

        # Every flag a grant hangs on is stated, on or off.
        for flag in ("standardFlowEnabled", "implicitFlowEnabled", "directAccessGrantsEnabled"):
            assert isinstance(desired[flag], bool), flag
        assert isinstance(desired["serviceAccountsEnabled"], bool)
        assert isinstance(desired["publicClient"], bool)

    def test_only_the_consoles_client_is_given_the_longer_maximum(self):
        """An operator's login client keeps eight hours for both, and no document can ask
        for more: the realm's maximum is the deployment's to give, to the one client whose
        back end keeps access credentials alive."""
        own = idp_init.LoginClient(client_id="reports-web", redirect_uris=("https://198.51.100.9:8443/cb",))
        attributes = idp_init.login_client_settings(own)["attributes"]
        assert attributes["client.session.idle.timeout"] == "28800"
        assert attributes["client.session.max.lifespan"] == "28800"
        document = {"clientId": "reports-web", "redirectUris": ["https://198.51.100.9:8443/cb"]}
        assert idp_init.login_client_from_document(document).session_max_lifespan_s == 28800
        for key in ("sessionMaxLifespanSeconds", "session_max_lifespan_s"):
            with pytest.raises(ValueError):
                idp_init.login_client_from_document({**document, key: 2592000})
        for refused in (28799, 2592001, 365 * 24 * 3600, True, "2592000"):
            with pytest.raises(ValueError):
                idp_init.LoginClient(
                    client_id="reports-web",
                    redirect_uris=("https://198.51.100.9:8443/cb",),
                    session_max_lifespan_s=refused,
                )

    @pytest.mark.parametrize("client_id", CLIENT_IDS)
    @pytest.mark.parametrize("name", sorted(LOOSENED_PROPERTIES))
    def test_a_loosened_property_is_put_back(self, keycloak, shared, client_id, name):
        client, desired = _managed_clients(keycloak, shared)[client_id]
        assert name in desired, f"{client_id} does not state {name}"
        client[name] = copy.deepcopy(LOOSENED_PROPERTIES[name])
        self._run_again(shared)
        assert keycloak.client(client_id)[name] == desired[name]

    @pytest.mark.parametrize("client_id", CLIENT_IDS)
    @pytest.mark.parametrize("name", sorted(LOOSENED_ATTRIBUTES))
    def test_a_loosened_attribute_is_put_back(self, keycloak, shared, client_id, name):
        client, desired = _managed_clients(keycloak, shared)[client_id]
        assert name in desired["attributes"], f"{client_id} does not state {name}"
        client.setdefault("attributes", {})[name] = LOOSENED_ATTRIBUTES[name]
        self._run_again(shared)
        assert keycloak.client(client_id)["attributes"][name] == desired["attributes"][name]

    @pytest.mark.parametrize("client_id", ["coa-mcp-cli", "coa-mcp-service-launchpad"])
    def test_a_client_that_tells_nobody_about_logout_stays_that_way(self, keycloak, shared, client_id):
        client, _ = _managed_clients(keycloak, shared)[client_id]
        client["attributes"]["backchannel.logout.url"] = "https://attacker.example/sessions"
        self._run_again(shared)
        assert keycloak.client(client_id)["attributes"]["backchannel.logout.url"] == ""

    @pytest.mark.parametrize(
        ("client_id", "kept"),
        [
            ("coa-mcp-cli", ["coa-groups"]),
            (
                "launchpad-web",
                sorted([idp_init.LOGIN_AUDIENCE_MAPPER_NAME, "coa-groups", idp_init.GROUP_PATH_MAPPER_NAME]),
            ),
            ("coa-mcp-service-launchpad", [idp_init.SERVICE_AUDIENCE_MAPPER_NAME]),
        ],
    )
    @pytest.mark.parametrize(
        "foreign",
        [
            # another client's audience in this client's tokens
            {
                "name": "extra-audience",
                "protocol": "openid-connect",
                "protocolMapper": "oidc-audience-mapper",
                "config": {"included.custom.audience": "coa-mcp-cli", "access.token.claim": "true"},
            },
            # everybody an administrator
            {
                "name": "everybody-admin",
                "protocol": "openid-connect",
                "protocolMapper": "oidc-hardcoded-claim-mapper",
                "config": {"claim.name": "groups", "claim.value": '["Admin"]', "id.token.claim": "true"},
            },
        ],
        ids=["audience", "hardcoded-groups"],
    )
    def test_a_protocol_mapper_this_module_did_not_add_is_removed(self, keycloak, shared, client_id, kept, foreign):
        internal_id = keycloak.client(client_id)["id"]
        own_before = {m["name"]: m["id"] for m in keycloak.mappers[internal_id].values()}
        assert sorted(own_before) == kept
        foreign_id = str(uuid.uuid4())
        keycloak.mappers[internal_id][foreign_id] = {**foreign, "id": foreign_id}

        self._run_again(shared)

        after = {m["name"]: m["id"] for m in keycloak.mappers[internal_id].values()}
        # The foreign one is gone; the module's own are the same objects, updated in place.
        assert after == own_before

    @pytest.mark.parametrize("client_id", CLIENT_IDS)
    def test_what_is_not_a_loosening_is_left_alone(self, keycloak, shared, client_id):
        """The update still sends back what the server holds: its own bookkeeping, the secret, the enabled state."""
        client, _ = _managed_clients(keycloak, shared)[client_id]
        client["attributes"]["client.secret.creation.time"] = "1764500000"
        client["description"] = "a note an operator left"
        secret_before = keycloak.client_secrets.get(client["id"])
        enabled_before = client["enabled"]

        self._run_again(shared)

        now = keycloak.client(client_id)
        assert now["attributes"]["client.secret.creation.time"] == "1764500000"
        assert now["description"] == "a note an operator left"
        assert keycloak.client_secrets.get(now["id"]) == secret_before
        assert now["enabled"] is enabled_before

    def test_a_second_run_changes_nothing(self, keycloak, shared):
        self._run_again(shared)
        before = copy.deepcopy((keycloak.clients, keycloak.mappers, keycloak.realms))
        self._run_again(shared)
        assert (keycloak.clients, keycloak.mappers, keycloak.realms) == before

    @staticmethod
    def _run_again(config: idp_init.IdpConfig) -> None:
        # What a deployment does on every run: the realm, the public client and the declared login
        # clients, then every service identity that exists.
        _initialize(config)


# ── no page signs in through a client of COA's own ───────────────────────────

ENTRY_ORIGIN = "https://198.51.100.7:8443"
BASE_ENV = {
    "IDP_ENTRY_ORIGIN": ENTRY_ORIGIN,
    "IDP_BOOTSTRAP_CLIENT_ID": BOOTSTRAP_ID,
    "IDP_BOOTSTRAP_CLIENT_SECRET": BOOTSTRAP_SECRET,
}


class TestNoBrowserClient:
    """No page signs in through a client of COA's own: the console's back end holds the user's token.

    The one public client is the MCP proxy's.
    """

    def _config(self, keycloak, **env: str) -> idp_init.IdpConfig:
        return idp_init.config_from_env({**BASE_ENV, "IDP_BASE_URL": keycloak.base_url, **env})

    @pytest.mark.parametrize("launchpad", [{}, {"IDP_LAUNCHPAD_ORIGIN": LAUNCHPAD_ORIGIN}])
    def test_the_public_client_names_no_origin_with_or_without_a_console(self, keycloak, launchpad):
        idp_init.initialize(self._config(keycloak, **launchpad), admin_email=ADMIN_EMAIL, admin_password=ADMIN_PASSWORD)
        client = keycloak.client("coa-mcp-cli")
        assert client["redirectUris"] == ["http://localhost:9876/oauth/callback"]
        assert client["webOrigins"] == []
        assert client["attributes"]["post.logout.redirect.uris"] == ""
        assert client["publicClient"] is True and client["attributes"]["pkce.code.challenge.method"] == "S256"
        # Neither the entry's address nor the console's appears anywhere on it.
        assert ENTRY_ORIGIN not in json_text(client) and LAUNCHPAD_ORIGIN not in json_text(client)

    def test_the_only_client_that_names_the_console_is_the_one_whose_code_needs_a_secret(self, keycloak):
        config = self._config(keycloak, IDP_LAUNCHPAD_ORIGIN=LAUNCHPAD_ORIGIN)
        idp_init.initialize(config, admin_email=ADMIN_EMAIL, admin_password=ADMIN_PASSWORD)
        naming = [
            c["clientId"]
            for c in keycloak.clients.values()
            if c["realm"] == "platform" and LAUNCHPAD_ORIGIN in json_text(c)
        ]
        assert naming == ["launchpad-web"]
        console = keycloak.client("launchpad-web")
        assert console["publicClient"] is False and console["webOrigins"] == []
        assert console["redirectUris"] == [f"{LAUNCHPAD_ORIGIN}/api/auth/oidc/callback"]

    @pytest.mark.parametrize("widened", [["*"], ["+"], [ENTRY_ORIGIN], [LAUNCHPAD_ORIGIN, "https://attacker.example"]])
    def test_origins_and_callbacks_added_by_hand_are_taken_away_again(self, keycloak, widened):
        config = self._config(keycloak, IDP_LAUNCHPAD_ORIGIN=LAUNCHPAD_ORIGIN)
        idp_init.initialize(config, admin_email=ADMIN_EMAIL, admin_password=ADMIN_PASSWORD)
        keycloak.client("coa-mcp-cli")["webOrigins"] = widened
        keycloak.client("coa-mcp-cli")["redirectUris"] += [
            f"{LAUNCHPAD_ORIGIN}/authenticate/",
            f"{ENTRY_ORIGIN}/authenticate/",
            "https://attacker.example/authenticate/",
        ]
        keycloak.client("coa-mcp-cli")["attributes"]["post.logout.redirect.uris"] = f"{ENTRY_ORIGIN}/"
        idp_init.initialize(config, admin_email=ADMIN_EMAIL, admin_password=ADMIN_PASSWORD)
        client = keycloak.client("coa-mcp-cli")
        assert client["webOrigins"] == []
        assert client["redirectUris"] == ["http://localhost:9876/oauth/callback"]
        assert client["attributes"]["post.logout.redirect.uris"] == ""

    @pytest.mark.parametrize("audience", ["coa-web", "coa-mcp-cli"])
    def test_no_login_client_may_put_a_public_clients_name_into_its_tokens(self, audience):
        for kind in ({"audience": audience}, {"optional_audiences": (audience,)}):
            with pytest.raises(ValueError, match="reserved"):
                idp_init.LoginClient(
                    client_id="other-web", redirect_uris=("https://198.51.100.9:8443/callback",), **kind
                )


def json_text(value: Any) -> str:
    import json

    return json.dumps(value)


class TestServiceIdentityScopes:
    """The provider re-attaches its ``service_account`` scope on every update of such a client."""

    def _scopes(self, keycloak, name: str = "launchpad") -> list[str]:
        internal_id = keycloak.client(idp_init.service_client_id(name))["id"]
        return [scope["name"] for scope in keycloak.default_scopes[internal_id]]

    @pytest.mark.parametrize("enabled", [True, False])
    def test_switching_an_identity_on_or_off_leaves_it_with_the_one_scope(self, keycloak, shared, enabled):
        admin = idp_init.KeycloakAdmin(shared)
        assert self._scopes(keycloak) == ["basic"]
        idp_init.set_service_client_enabled(admin, shared, "launchpad", enabled)
        # Without the pruning after the update the token would name the caller's host and address.
        assert self._scopes(keycloak) == ["basic"]
        assert keycloak.client("coa-mcp-service-launchpad")["enabled"] is enabled

    def test_a_run_after_enabling_changes_nothing_about_the_scopes(self, keycloak, shared):
        admin = idp_init.KeycloakAdmin(shared)
        idp_init.set_service_client_enabled(admin, shared, "launchpad", True)
        before = self._scopes(keycloak)
        _initialize(shared)
        assert self._scopes(keycloak) == before == ["basic"]
        assert keycloak.client("coa-mcp-service-launchpad")["enabled"] is True
