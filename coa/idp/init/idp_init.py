# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Idempotent initializer for the self-hosted identity provider (Keycloak).

Drives the Keycloak Admin REST API so that the realm, the public client, the
admin group and the first administrator exist and carry the settings COA needs.
Running it again changes nothing that is already right, and repairs what is not.

The realm is shared: other applications of the same environment (the Launchpad
console) sign their users in through it, each with a login client of its own
(``ensure_login_client``).

Standard library only: the same file is the body of the deploy-time Lambda
(``handler.py``) and of the local verification gate (``idp/scripts``).

Secrets (the bootstrap client secret, user passwords) are passed in as values the
caller read from Secrets Manager or from its environment. Nothing here writes
them to a log, an exception message or a return value.
"""

from __future__ import annotations

import json
import re
import secrets
import ssl
import string
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any

import registration

# The one realm of the environment. It belongs to the environment, not to one product: its
# name is in the issuer every application of the environment configures. It is fixed, not a
# setting: the entry (coa_entry.routing.IDP_REALM), the infrastructure (IDP_REALM in
# oidc-settings.ts) and the JWKS listener hold the same name, and a contract test keeps
# them equal.
REALM = "platform"
# What the sign-in page shows above the form.
REALM_DISPLAY_NAME = "统一登录"
# The realm's sign-in pages wear the console's look: a login theme in the provider's image
# (idp/keycloak/themes/platform; style sheets and the sign-in page's introduction, Keycloak's
# own pages underneath), named here. A realm that names a theme the image does not have is
# shown Keycloak's default.
LOGIN_THEME = "platform"
# The same theme has the account page's part (idp/keycloak/themes/platform/account): Keycloak's
# own page with one script, which keeps the address made up for an account without a mailbox
# (placeholder_email) off the page.
ACCOUNT_THEME = LOGIN_THEME
# What stands where the console has its top bar: the product's name, the small tag next to
# it, then what this page is. The same words as the console's brand slot
# (launchpad/frontend/src/lib/product.ts, locales `brandRegion`); a test at the repository's
# root keeps them equal. Keycloak prints this HTML as it is, so it is a constant, never input.
PRODUCT_NAME = "Launchpad-CN with Context"
PRODUCT_REGION_TAG = "中国区专用"
REALM_BRAND_HTML = (
    f'<span class="lp-brand-name">{PRODUCT_NAME}</span>'
    f'<span class="lp-brand-tag">{PRODUCT_REGION_TAG}</span>'
    f'<span class="lp-brand-realm">{REALM_DISPLAY_NAME}</span>'
)
# Keycloak prints the realm's one display name into the tab's title ("loginTitle", "Sign in to {0}")
# and into the header ("loginTitleHtml", "{0}" of displayNameHtml), so an English page read
# "Sign in to 统一登录". The realm's texts per language take the place of those two messages
# (registration.ensure_messages writes them with the form's texts): the English header is the same
# line in English, the tag the console's English `brandRegion`; the Chinese page keeps the display
# names in its header. Texts of the realm, not of the image: changing them re-runs the initializer
# and leaves the sign-in service running.
PRODUCT_REGION_TAG_EN = "China Region"
REALM_DISPLAY_NAME_EN = "Single sign-on"
PAGE_FRAME: dict[str, dict[str, str]] = {
    "zh-CN": {"loginTitle": f"登录 · {PRODUCT_NAME}"},
    "en": {
        "loginTitle": f"Sign in · {PRODUCT_NAME}",
        "loginTitleHtml": (
            f'<span class="lp-brand-name">{PRODUCT_NAME}</span>'
            f'<span class="lp-brand-tag">{PRODUCT_REGION_TAG_EN}</span>'
            f'<span class="lp-brand-realm">{REALM_DISPLAY_NAME_EN}</span>'
        ),
    },
}
# The one public client: the MCP command-line proxy's (packages/mcp-proxy). No browser page
# signs in through a client of COA's own: the data pages are routes of the Launchpad
# console, whose back end holds the user's token (docs/cn/interfaces/entry.md).
DEFAULT_CLIENT_ID = "coa-mcp-cli"
# Ids no client of the realm may take, as its id or as an audience. ``coa-web`` is the id of
# a public client for browser pages: through such a client a page script could turn a
# signed-in person's session into tokens.
RESERVED_CLIENT_IDS = ("coa-web",)
DEFAULT_ADMIN_GROUP = "Admin"
# Who administers the Launchpad console: a group of its own, so that "administrator of COA"
# (the group above, mapped to COA's platform-admin role) and "administrator of the console"
# can be different people. The console reads the group from the ``groups`` claim of the
# tokens its own client is issued and makes a member an administrator at sign-in; nothing
# in COA is granted to the group. Named like the group of the console's users
# (``launchpad-users``). Only an operator puts somebody in it (add-user) or takes somebody
# out (remove-from-group); an approval of an application never can.
CONSOLE_ADMIN_GROUP = "launchpad-admins"
GROUP_CLAIM = "groups"
GROUP_MAPPER_NAME = "coa-groups"
# The same memberships as full paths ("/launchpad-admins"), in the ID token of a login client
# that asks for groups: what the Launchpad console decides "is an administrator" by. A group
# of the same name one level down ("/launchpad-users/launchpad-admins") has another path, so
# it does not make anybody one; the bare names of ``GROUP_CLAIM`` could not tell the two apart.
GROUP_PATH_CLAIM = "group_paths"
GROUP_PATH_MAPPER_NAME = "console-group-paths"

# The MCP proxy's fixed loopback callback (packages/mcp-proxy/src/auth.ts).
MCP_LOOPBACK_REDIRECT = "http://localhost:9876/oauth/callback"

# Lifetimes, in seconds. The ID token has the access token's lifespan in Keycloak.
#   The realm's default is short: it is what a client without a lifetime of its own gets (the
#   account pages), and no such token is accepted by anything in COA.
#   The MCP proxy takes ONE token when it starts and hands it to the process it launches,
#   which never renews it: its token lasts an hour, as long as such a session is expected to.
#   That token is good for the MCP endpoint only (the entry refuses it everywhere else).
#   A login client's access token lasts fifteen minutes (LOGIN_ACCESS_TOKEN_LIFESPAN_S).
REALM_TOKEN_LIFESPAN_S = 600
MCP_TOKEN_LIFESPAN_S = 3600
#   A person's session at the provider (the browser's cookie there, and the bound of the MCP
#   proxy's refresh token, which lives in a file on that person's machine).
SSO_SESSION_IDLE_S = 24 * 3600
SSO_SESSION_MAX_S = 30 * 24 * 3600
#   A login client's refresh token is held by its back end, not by a browser, and is of use
#   only while the application's own session lasts: eight hours, the console's session.
#   That is both how long such a token may go unused and — for every login client but the
#   console's — how long after the sign-in the last one stops working.
LOGIN_SESSION_S = 8 * 3600
#   The Launchpad console's client alone has NO maximum of its own below the realm's, with
#   the same eight idle hours: the console lets a person confirm an access credential for
#   its /v1 API that lasts seven days (launchpad docs/cn/interfaces/api-access.md), and each
#   turn of such a credential trades a refresh token for the 15-minute token COA accepts.
#   The seven days are the console's to enforce, on every use — not this provider's: a
#   client's maximum here counts from the FIRST sign-in of that client in the person's
#   session at the provider, and neither a later sign-in in the same browser nor the
#   confirmation of a credential starts it again (measured). A maximum near the
#   credential's lifetime would therefore cut short every credential confirmed later in such a
#   session (signed in on Monday, confirmed on Friday: dead the next Monday). The console's
#   back end keeps a credential's token alive by trading it every two hours; a token it
#   stops using — a console sign-in after its eight hours, an ended credential — is
#   revoked by it and, failing that, dead here eight hours after it was issued.
LAUNCHPAD_SESSION_MAX_S = SSO_SESSION_MAX_S

# Brute-force protection of the users' realm (realm_settings): Keycloak's own defaults, pinned.
BRUTE_FORCE_FAILURES = 30
BRUTE_FORCE_WAIT_INCREMENT_S = 60
BRUTE_FORCE_MAX_WAIT_S = 900
# At least twelve characters, and not the login name itself.
PASSWORD_POLICY = "length(12) and notUsername(undefined)"  # noqa: S105 - a policy, not a password

# What a client could be loosened with and no client of this module uses. An existing client
# is updated by sending back what the server holds with the desired settings on top, so a
# property that is not named stays whatever somebody set it to. These are named, for every
# client this module manages, on every run (an attribute set to "" is removed).
CLIENT_NEVER: dict[str, Any] = {
    "bearerOnly": False,
    # No UMA / fine-grained authorization services, no front-channel logout frames.
    "authorizationServicesEnabled": False,
    "frontchannelLogout": False,
    "surrogateAuthRequired": False,
    # No URL of the client's own that the server would redirect to or call.
    "rootUrl": "",
    "baseUrl": "",
    "adminUrl": "",
    # No authentication flow of the client's own in place of the realm's.
    "authenticationFlowBindingOverrides": {},
}
CLIENT_ATTRIBUTES_NEVER: dict[str, str] = {
    # Grants beyond the one each client is given.
    "oauth2.device.authorization.grant.enabled": "false",
    "oidc.ciba.grant.enabled": "false",
    "standard.token.exchange.enabled": "false",
    "frontchannel.logout.url": "",
    # Session lifetimes are the realm's; no client stretches or pins its own.
    "client.session.idle.timeout": "",
    "client.session.max.lifespan": "",
    "client.offline.session.idle.timeout": "",
    "client.offline.session.max.lifespan": "",
}

# Clients Keycloak creates in every realm. COA signs users in through its own client
# only, so each default client is either switched off or kept with every grant that
# takes a password or a client secret switched off.
#   admin-cli               public, password grant enabled by default -> a password
#                           oracle on the token endpoint. Disabled.
#   security-admin-console  the admin console's client; the console is not exposed. Disabled.
#   broker                  identity brokering; no external identity provider. Disabled.
#   account, account-console  kept: the self-service page where a user changes their
#                           own password (the only way to do so without an operator).
#   realm-management        kept: bearer-only holder of the realm's admin role
#                           definitions; it cannot obtain tokens.
DISABLED_DEFAULT_CLIENTS = ("admin-cli", "security-admin-console", "broker")
# In the master realm nobody signs in at all (administration is the bootstrap service
# account, by client credentials), so the account pages go as well.
DISABLED_MASTER_CLIENTS = (*DISABLED_DEFAULT_CLIENTS, "account", "account-console")
# Grants no client other than the bootstrap service account may use.
_NO_DIRECT_GRANTS = {
    "directAccessGrantsEnabled": False,
    "implicitFlowEnabled": False,
    "serviceAccountsEnabled": False,
}
MASTER_REALM = "master"
# The required action Keycloak puts on an account that signs in with an unverified address.
VERIFY_EMAIL_ACTION = "VERIFY_EMAIL"
# A login name that is not an e-mail address: what the Launchpad console also takes as a
# user name, lower-cased as Keycloak stores it. No "@", so it can never be mistaken for,
# or collide with, somebody's address.
_USERNAME = re.compile(r"[a-z0-9][a-z0-9._-]{2,31}")
# Top-level domain of the address an account gets when its operator names none (RFC 2606:
# reserved, never delegated). Nobody can receive mail at it or prove they own it.
PLACEHOLDER_EMAIL_TLD = "invalid"
# Login names Keycloak gives the service accounts of clients ("service-account-<client id>").
SERVICE_ACCOUNT_USERNAME_PREFIX = "service-account-"

# Service identities: one confidential client each, client credentials only.
SERVICE_CLIENT_PREFIX = "coa-mcp-service-"
SERVICE_AUDIENCE = "coa-mcp-service"
SERVICE_AUDIENCE_MAPPER_NAME = "coa-mcp-service-audience"
SERVICE_TOKEN_LIFESPAN_S = 300
# "basic" carries ``sub`` (Keycloak 25 and later); every other default scope is removed.
SERVICE_DEFAULT_SCOPES_KEPT = ("basic",)
_SERVICE_NAME = re.compile(r"[a-z][a-z0-9]{1,15}")

# Login clients: one confidential client per application that signs users in through
# the realm with its own back end (Authorization Code + PKCE, the secret stays there).
# The attribute marks the clients this module created; it never touches any other.
LOGIN_CLIENT_MARKER = "login.client.managed"
LOGIN_AUDIENCE_MAPPER_NAME = "login-audience"
# An access token of a login client is what its back end hands on, on the user's
# behalf, for one call: fifteen minutes, the longest a synchronous call runs.
LOGIN_ACCESS_TOKEN_LIFESPAN_S = 900
_LOGIN_ACCESS_TOKEN_LIFESPAN_RANGE_S = (60, 3600)
# Default scopes a login client keeps: ``sub``, the e-mail (with ``email_verified``),
# the user name, and the authentication context. "roles" goes: it would add realm roles
# and the audience "account"; "web-origins" goes: the browser never calls the token endpoint.
LOGIN_DEFAULT_SCOPES_KEPT = ("basic", "email", "profile", "acr")
_LOGIN_NAME = re.compile(r"[a-z][a-z0-9-]{2,39}")
_LOGIN_URI_LIMIT = 10
# Clients Keycloak creates in every realm; a login client may not take one of their ids.
# Client scopes Keycloak creates in every realm. An optional audience is granted through a
# scope of its own name, which therefore may not be one of these.
KEYCLOAK_SCOPE_NAMES = (
    "acr",
    "address",
    "basic",
    "email",
    "microprofile-jwt",
    "offline_access",
    "organization",
    "phone",
    "profile",
    "role_list",
    "roles",
    "saml_organization",
    "service_account",
    "web-origins",
    "openid",
)
BUILT_IN_CLIENTS = (
    "account",
    "account-console",
    "admin-cli",
    "broker",
    "realm-management",
    "security-admin-console",
)

# The Launchpad console's login client, declared by the deployment (IDP_LAUNCHPAD_ORIGIN).
LAUNCHPAD_CLIENT_ID = "launchpad-web"
LAUNCHPAD_CALLBACK_PATH = "/api/auth/oidc/callback"
# Where the console's back end is told that a user's session ended at the identity provider
# (OIDC Back-Channel Logout 1.0): a sign-out from another application, or disable-user.
LAUNCHPAD_BACKCHANNEL_LOGOUT_PATH = "/api/auth/oidc/backchannel-logout"
# The two audiences a token of the console's client can carry. They are two on purpose:
#
# ``coa-mcp-delegated``, on every access token of the client. The console's back end sends it
#   along when one of its agents calls COA for a user; it travels into the agent's runtime.
#   Only a service runtime of the MCP endpoint (and the serve runtime behind it) accepts it,
#   and there it is fenced in by the pinned namespace and the read-only tools
#   (docs/cn/interfaces/mcp-service-identity.md section 3a).
# ``coa-console``, only on a token asked for with the scope of that name. The console's back
#   end puts it on the requests of COA's pages that it forwards to the entry; it never leaves
#   the console's host. The entry accepts it for the API, the question service and downloads,
#   which is everything the user may do in COA - so it must not be the audience above: a
#   token that leaked from an agent's runtime would then be the user's whole access
#   (docs/cn/interfaces/entry.md).
DELEGATED_AUDIENCE = "coa-mcp-delegated"
CONSOLE_AUDIENCE = "coa-console"
# Attribute that marks a client scope this module created for an optional audience.
LOGIN_SCOPE_MARKER = "login.scope.managed"
_OPTIONAL_AUDIENCE_LIMIT = 4

_HTTP_TIMEOUT_S = 15
_ERROR_BODY_LIMIT = 300


class IdpError(RuntimeError):
    """An Admin API call failed. The message never contains request bodies."""

    def __init__(self, message: str, status: int | None = None) -> None:
        """Record the message and, when the server answered, its HTTP status."""
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class IdpConfig:
    """Where the identity provider is and what it must look like.

    Attributes:
        base_url: URL the initializer uses to reach Keycloak, including the ``/idp``
            path. Inside the VPC this is the private address, not the entry.
        entry_origin: The public origin, ``https://<ENTRY_IP>:8443``. Redirect URIs
            and allowed web origins are derived from it.
        bootstrap_client_id: Client id of the bootstrap admin service account in the
            ``master`` realm (``KC_BOOTSTRAP_ADMIN_CLIENT_ID``).
        bootstrap_client_secret: Its secret.
        client_id: The public client of the MCP command-line proxy.
        admin_group: Group mapped to ``platform-admin`` by ``claimsMappings``.
        extra_redirect_uris: Additional exact redirect URIs (local development).
        ca_file: CA bundle for ``base_url`` when it is HTTPS with a private CA.
        login_clients: Login clients the deployment declares; ``initialize`` creates
            them and re-applies their settings on every run.
    """

    base_url: str
    entry_origin: str
    bootstrap_client_id: str
    bootstrap_client_secret: str = field(repr=False)
    client_id: str = DEFAULT_CLIENT_ID
    admin_group: str = DEFAULT_ADMIN_GROUP
    extra_redirect_uris: tuple[str, ...] = ()
    ca_file: str | None = None
    login_clients: tuple[LoginClient, ...] = ()

    def __post_init__(self) -> None:
        """Reject values that would produce a wrong issuer or redirect URI."""
        declared = [spec.client_id for spec in self.login_clients]
        if len(set(declared)) != len(declared):
            raise ValueError(f"login_clients names a client twice: {sorted(declared)}")
        for name in ("base_url", "entry_origin"):
            value = getattr(self, name)
            parsed = urllib.parse.urlsplit(value)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise ValueError(f"{name} must be an http(s) URL, got {value!r}")
            if value.endswith("/"):
                raise ValueError(f"{name} must not end with '/', got {value!r}")
        origin = urllib.parse.urlsplit(self.entry_origin)
        if origin.path or origin.query or origin.fragment:
            raise ValueError(f"entry_origin must be scheme://host[:port] only, got {self.entry_origin!r}")
        if not self.bootstrap_client_secret:
            raise ValueError("bootstrap_client_secret is empty")
        if self.client_id in RESERVED_CLIENT_IDS:
            raise ValueError(f"client_id {self.client_id!r} is reserved")
        for uri in self.extra_redirect_uris:
            # No page of the entry or of any other https origin signs in through this client.
            if urllib.parse.urlsplit(uri).hostname not in ("localhost", "127.0.0.1"):
                raise ValueError(f"extra_redirect_uris may name loopback addresses only, got {uri!r}")

    @property
    def redirect_uris(self) -> list[str]:
        """Exact redirect URIs registered on the client: the proxy's loopback callback, and nothing under any origin."""
        return sorted({MCP_LOOPBACK_REDIRECT, *self.extra_redirect_uris})

    @property
    def web_origins(self) -> list[str]:
        """Origins whose pages may call the token endpoint for this client: none. The proxy is not a page."""
        return []

    @property
    def post_logout_redirect_uris(self) -> list[str]:
        """Where a browser may land after a logout started with this client: nowhere."""
        return []

    def public_issuer(self, path_prefix: str = "/idp") -> str:
        """The issuer every verifier and client uses: entry origin + prefix + realm."""
        return f"{self.entry_origin}{path_prefix}/realms/{REALM}"


class KeycloakAdmin:
    """Minimal Admin REST client: bearer token from the bootstrap service account."""

    def __init__(self, config: IdpConfig) -> None:
        """Prepare the TLS context; no network call is made here."""
        self._config = config
        self._token: str | None = None
        self._token_expires_at = 0.0
        self._ssl_context: ssl.SSLContext | None = None
        if config.base_url.startswith("https://"):
            self._ssl_context = ssl.create_default_context(cafile=config.ca_file)

    # ── transport ────────────────────────────────────────────────────────────
    def _open(self, request: urllib.request.Request) -> tuple[int, dict[str, str], bytes]:
        try:
            # The URL scheme is validated to http/https in IdpConfig.
            with urllib.request.urlopen(request, timeout=_HTTP_TIMEOUT_S, context=self._ssl_context) as resp:  # noqa: S310  # nosec B310
                return resp.status, dict(resp.headers.items()), resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers.items()), exc.read()
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise IdpError(f"cannot reach the identity provider at {self._config.base_url}: {exc}") from exc

    def _access_token(self) -> str:
        if self._token and time.time() < self._token_expires_at:
            return self._token
        form = urllib.parse.urlencode(
            {
                "grant_type": "client_credentials",
                "client_id": self._config.bootstrap_client_id,
                "client_secret": self._config.bootstrap_client_secret,
            }
        ).encode()
        request = urllib.request.Request(  # noqa: S310
            f"{self._config.base_url}/realms/master/protocol/openid-connect/token",
            data=form,
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        )
        status, _headers, body = self._open(request)
        if status != 200:
            # The body of a failed token request can name the client; it never echoes the secret.
            raise IdpError(f"bootstrap admin login failed: HTTP {status} {_short(body)}", status)
        payload = json.loads(body)
        self._token = str(payload["access_token"])
        self._token_expires_at = time.time() + max(int(payload.get("expires_in", 60)) - 15, 5)
        return self._token

    def request(
        self,
        method: str,
        path: str,
        body: Any | None = None,
        *,
        query: dict[str, str] | None = None,
        ok: tuple[int, ...] = (200, 201, 204),
        allow: tuple[int, ...] = (),
    ) -> tuple[int, dict[str, str], Any]:
        """Call ``/admin/realms{path}``. Returns ``(status, headers, parsed JSON or None)``.

        A status in *ok* or *allow* is returned to the caller; anything else raises.
        The request body is never part of an error message.
        """
        url = f"{self._config.base_url}/admin/realms{path}"
        if query:
            url = f"{url}?{urllib.parse.urlencode(query)}"
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Authorization": f"Bearer {self._access_token()}", "Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, method=method, headers=headers)  # noqa: S310
        status, resp_headers, raw = self._open(request)
        if status not in ok and status not in allow:
            raise IdpError(f"{method} /admin/realms{path} failed: HTTP {status} {_short(raw)}", status)
        parsed: Any = None
        if raw and "json" in resp_headers.get("Content-Type", resp_headers.get("content-type", "")):
            parsed = json.loads(raw)
        return status, resp_headers, parsed


def _short(body: bytes) -> str:
    return body[:_ERROR_BODY_LIMIT].decode("utf-8", errors="replace")


def _created_id(headers: dict[str, str]) -> str:
    location = headers.get("Location") or headers.get("location") or ""
    return location.rstrip("/").rsplit("/", maxsplit=1)[-1]


# ── desired state ────────────────────────────────────────────────────────────


def realm_settings(config: IdpConfig) -> dict[str, Any]:
    """Realm settings COA depends on. Applied on create and re-applied on every run."""
    return {
        "realm": REALM,
        "enabled": True,
        "displayName": REALM_DISPLAY_NAME,
        "displayNameHtml": REALM_BRAND_HTML,
        "loginTheme": LOGIN_THEME,
        "accountTheme": ACCOUNT_THEME,
        # Requests arrive over HTTP from the entry service inside the VPC; the entry
        # sets X-Forwarded-Proto. A request that looks external and not HTTPS is refused.
        "sslRequired": "external",
        # Grants are keyed by e-mail: unique, and not self-service. The login name is a
        # field of its own: by default the e-mail again, or a plain name the operator
        # gives (the first administrator's "admin"); either signs the account in.
        # An operator creates accounts (add-user) and marks their address verified. A person
        # may also apply for one on the realm's registration page: that account cannot sign
        # in until an administrator approves it (registration.py). Whether the page is open
        # is not stated here: it follows a rule of its own (apply_registration_switch),
        # and ensure_realm closes it for a realm that has no gate yet.
        "registrationEmailAsUsername": False,
        "loginWithEmailAllowed": True,
        "duplicateEmailsAllowed": False,
        "editUsernameAllowed": False,
        # An account whose address is not marked verified cannot finish signing in: the
        # realm then demands a verification that, without a mail server, cannot be
        # completed. So no token ever carries an e-mail nobody vouched for, whatever
        # created the account.
        "verifyEmail": True,
        # No mail server in the deployment, so no self-service reset.
        "resetPasswordAllowed": False,
        "rememberMe": False,
        # Wrong passwords for one account are counted, and after BRUTE_FORCE_FAILURES of them
        # the account refuses every password, the right one included, for a while: one
        # minute more per further round, never longer than BRUTE_FORCE_MAX_WAIT_S, and never
        # for good. That is the trade: somebody who knows a person's address can keep that
        # person out for up to a quarter of an hour per round (the operator sees it in the
        # sign-in events and can clear it); without it a password could be guessed at leisure.
        # The numbers are stated, not left to the server: a realm update only changes what it
        # names, so an unnamed one would stay whatever somebody set it to (a failure count
        # nobody reaches, or a permanent lockout that a stranger could trigger).
        "bruteForceProtected": True,
        "permanentLockout": False,
        "failureFactor": BRUTE_FORCE_FAILURES,
        "waitIncrementSeconds": BRUTE_FORCE_WAIT_INCREMENT_S,
        "maxFailureWaitSeconds": BRUTE_FORCE_MAX_WAIT_S,
        # The second rule is for the password somebody chooses on the registration page.
        "passwordPolicy": PASSWORD_POLICY,
        # The pages a person sees are in the console's two languages, Chinese first.
        "internationalizationEnabled": True,
        "supportedLocales": list(registration.LOCALES),
        "defaultLocale": registration.DEFAULT_LOCALE,
        "accessTokenLifespan": REALM_TOKEN_LIFESPAN_S,
        "ssoSessionIdleTimeout": SSO_SESSION_IDLE_S,
        "ssoSessionMaxLifespan": SSO_SESSION_MAX_S,
        # The client cannot request offline tokens (see ensure_client); should one ever be
        # issued it is bound by the same maximum as an ordinary session.
        "offlineSessionMaxLifespanEnabled": True,
        "offlineSessionMaxLifespan": SSO_SESSION_MAX_S,
        "offlineSessionIdleTimeout": SSO_SESSION_IDLE_S,
        # Sign-in and admin events go to the task log (listener "jboss-logging") and are
        # kept for 30 days in the database. Events carry no token and no password; admin
        # event details (request bodies) are left off for that reason.
        "eventsEnabled": True,
        "eventsListeners": ["jboss-logging"],
        "eventsExpiration": SSO_SESSION_MAX_S,
        "adminEventsEnabled": True,
        "adminEventsDetailsEnabled": False,
        # Refresh tokens stay reusable until the session ends, on purpose. No browser holds
        # one (rotation is the remedy for that case). The console's back end uses one user's
        # refresh token from two places at once (the data pages and the agents' calls), and
        # the MCP proxy keeps its own in a file and handles no race: with rotation, the second
        # use of a replaced token is read as theft and ends the person's session.
        "revokeRefreshToken": False,
    }


def client_settings(config: IdpConfig) -> dict[str, Any]:
    """The one public client, the MCP proxy's: Authorization Code + PKCE (S256), no secret.

    Its code goes to a loopback address on the person's own machine and to no web origin, and
    no page may call the token endpoint for it: a script in a browser cannot use it.
    """
    return {
        "clientId": config.client_id,
        "name": "COA MCP command-line proxy",
        "enabled": True,
        "protocol": "openid-connect",
        "publicClient": True,
        "standardFlowEnabled": True,
        "implicitFlowEnabled": False,
        "directAccessGrantsEnabled": False,
        "serviceAccountsEnabled": False,
        "consentRequired": False,
        # Realm and client roles are not used by COA; keep them out of the tokens.
        "fullScopeAllowed": False,
        "redirectUris": config.redirect_uris,
        # No origin: the proxy calls the token endpoint from a process, not from a page, so
        # no cross-origin answer is ever needed. "+" and "*" never.
        "webOrigins": config.web_origins,
        **CLIENT_NEVER,
        "attributes": {
            **CLIENT_ATTRIBUTES_NEVER,
            "pkce.code.challenge.method": "S256",
            "post.logout.redirect.uris": "##".join(config.post_logout_redirect_uris),
            # Its own token lifetime (see MCP_TOKEN_LIFESPAN_S); nobody is told when a
            # session ends (a command-line tool has no back end to tell).
            "access.token.lifespan": str(MCP_TOKEN_LIFESPAN_S),
            "backchannel.logout.url": "",
        },
    }


def group_mapper() -> dict[str, Any]:
    """Protocol mapper that puts group names into the ``groups`` claim of the ID token.

    Attached to the client itself, not to a client scope, so the claim is present for
    ``scope=openid email profile``: the MCP proxy requests nothing else.
    """
    return {
        "name": GROUP_MAPPER_NAME,
        "protocol": "openid-connect",
        "protocolMapper": "oidc-group-membership-mapper",
        "config": {
            "claim.name": GROUP_CLAIM,
            # "Admin", not "/Admin": claimsMappings matches the bare group name.
            "full.path": "false",
            "multivalued": "true",
            "id.token.claim": "true",
            "access.token.claim": "true",
            "userinfo.token.claim": "true",
        },
    }


def group_path_mapper() -> dict[str, Any]:
    """Protocol mapper that puts the full paths of a person's groups into ``group_paths`` of the ID token only.

    Not in the access token: what COA's verifiers read stays the bare names of ``groups``.
    """
    return {
        "name": GROUP_PATH_MAPPER_NAME,
        "protocol": "openid-connect",
        "protocolMapper": "oidc-group-membership-mapper",
        "config": {
            "claim.name": GROUP_PATH_CLAIM,
            "full.path": "true",
            "multivalued": "true",
            "id.token.claim": "true",
            "access.token.claim": "false",
            "userinfo.token.claim": "false",
        },
    }


# ── ensure_* steps ───────────────────────────────────────────────────────────


def ensure_realm(admin: KeycloakAdmin, config: IdpConfig) -> bool:
    """Create the realm or re-apply its settings. Returns True when it was created."""
    desired = realm_settings(config)
    status, _h, current = admin.request("GET", f"/{REALM}", allow=(404,))
    if status == 404:
        # Created closed: the registration page opens at the end of the run, after the gate is in place.
        admin.request("POST", "", {**desired, "registrationAllowed": False})
        return True
    if (current or {}).get("browserFlow") not in registration.BROWSER_FLOWS:
        # A realm whose sign-in flow does not yet refuse unapproved accounts must not take registrations.
        desired = {**desired, "registrationAllowed": False}
    admin.request("PUT", f"/{REALM}", desired)
    return False


def ensure_user_profile(admin: KeycloakAdmin, config: IdpConfig) -> None:
    """What an account consists of: a login name, an address only an administrator sets, a contact address.

    A user who could change their own e-mail could take over another principal's grants, so
    ``email`` is an administrator's to set and is not asked for on the registration page:
    somebody who applies cannot name the address COA would know them by. What they type as
    their address goes into ``contactEmail``, which identifies nobody. First and last name
    are not used anywhere and are not part of an account: they would be two more fields on
    the registration page.
    """
    _s, _h, profile = admin.request("GET", f"/{REALM}/users/profile")
    attributes = {a["name"]: a for a in profile.get("attributes", [])}
    email = attributes.setdefault("email", {"name": "email"})
    # Required of an administrator who creates an account (add-user always gives one), not of
    # the person: an application has none until it is approved.
    email["required"] = {"roles": ["admin"]}
    email["permissions"] = {"view": ["admin", "user"], "edit": ["admin"]}
    username = attributes.setdefault("username", {"name": "username"})
    username["permissions"] = {"view": ["admin", "user"], "edit": ["admin"]}
    username["annotations"] = {
        **(username.get("annotations") or {}),
        "inputHelperTextAfter": "${" + registration.MESSAGE_LOGIN_NAME_HELP + "}",
        # The rule, for the browser: Keycloak's own form does not let it stop a submission
        # (novalidate), but the field knows whether it is in order and the theme shows it
        # (platform.css), and nothing longer than a login name can be typed.
        "inputTypePattern": registration.LOGIN_NAME_HTML_PATTERN,
        "inputTypeMaxlength": str(registration.LOGIN_NAME_MAX_LENGTH),
    }
    for name in ("firstName", "lastName"):
        attributes.pop(name, None)
    attributes[registration.CONTACT_ATTRIBUTE] = {
        "name": registration.CONTACT_ATTRIBUTE,
        "displayName": "${" + registration.MESSAGE_CONTACT_LABEL + "}",
        "validations": {"email": {}, "length": {"max": 254}},
        "annotations": {"inputHelperTextAfter": "${" + registration.MESSAGE_CONTACT_HELP + "}"},
        # Required of the person who applies; an account an operator opened has none, and is
        # never asked for it (registration.disable_profile_verification).
        "required": {"roles": ["user"]},
        "permissions": {"view": ["admin", "user"], "edit": ["admin", "user"]},
        "multivalued": False,
    }
    profile["attributes"] = list(attributes.values())
    admin.request("PUT", f"/{REALM}/users/profile", profile)


def assert_protocol_mappers(
    admin: KeycloakAdmin, internal_id: str, desired: dict[str, dict[str, Any] | None], *, owner: str = "clients"
) -> None:
    """Bring a managed client's own protocol mappers to exactly *desired* (name -> mapper, or None for "absent").

    A mapper is how a claim or an audience gets into a client's tokens, so a mapper this
    module did not put there is removed: one that adds another client's audience, or a
    fixed ``groups`` value, would otherwise survive every run. *owner* is ``clients`` or
    ``client-scopes``: a managed scope's mappers are held to the same rule.
    """
    mappers_path = f"/{REALM}/{owner}/{internal_id}/protocol-mappers/models"
    _s, _h, mappers = admin.request("GET", mappers_path)
    by_name = {str(m.get("name")): m for m in mappers or []}
    for name, existing in by_name.items():
        if desired.get(name) is None:
            admin.request("DELETE", f"{mappers_path}/{existing['id']}")
    for name, mapper in desired.items():
        if mapper is None:
            continue
        existing = by_name.get(name)
        if existing is None:
            admin.request("POST", mappers_path, mapper)
        else:
            # Keep whatever else the server stores on the mapper; only our keys are asserted.
            config_now = {**existing.get("config", {}), **mapper["config"]}
            body = {**mapper, "id": existing["id"], "config": config_now}
            admin.request("PUT", f"{mappers_path}/{existing['id']}", body)


def ensure_client(admin: KeycloakAdmin, config: IdpConfig) -> str:
    """Create or update the public client and its group mapper. Returns its internal id."""
    desired = client_settings(config)
    _s, _h, found = admin.request("GET", f"/{REALM}/clients", query={"clientId": config.client_id})
    if found:
        internal_id = str(found[0]["id"])
        current = found[0]
        merged = {**current, **desired, "attributes": {**current.get("attributes", {}), **desired["attributes"]}}
        admin.request("PUT", f"/{REALM}/clients/{internal_id}", merged)
    else:
        _s, headers, _b = admin.request("POST", f"/{REALM}/clients", desired)
        internal_id = _created_id(headers)

    # Optional scopes are scopes a caller may ask for. The proxy sends
    # "openid email profile" and nothing else, so none is needed; in particular
    # offline_access would hand out refresh tokens that outlive logout and the session.
    scopes_path = f"/{REALM}/clients/{internal_id}/optional-client-scopes"
    _s, _h, optional = admin.request("GET", scopes_path)
    for scope in optional or []:
        admin.request("DELETE", f"{scopes_path}/{scope['id']}")

    assert_protocol_mappers(admin, internal_id, {GROUP_MAPPER_NAME: group_mapper()})
    return internal_id


# ── service identities (confidential clients for unattended callers) ────────


def service_client_id(name: str) -> str:
    """Keycloak client id of the service identity *name*; refuses a name outside ``[a-z][a-z0-9]``."""
    if not _SERVICE_NAME.fullmatch(name):
        raise ValueError("service identity name must be 2 to 16 characters: a lower-case letter, then a-z or 0-9")
    return f"{SERVICE_CLIENT_PREFIX}{name}"


def service_client_settings(name: str) -> dict[str, Any]:
    """A confidential client that can do one thing: ask for a token as itself (client credentials).

    No browser flow, no password grant, no redirect URI. Its tokens are short-lived and
    carry the audience ``coa-mcp-service``, which only the serve runtime accepts.
    """
    return {
        "clientId": service_client_id(name),
        "name": f"COA MCP service identity: {name}",
        # Created disabled: no token can be had before enable-service-identity.
        "enabled": False,
        "protocol": "openid-connect",
        "publicClient": False,
        "clientAuthenticatorType": "client-secret",
        "standardFlowEnabled": False,
        "implicitFlowEnabled": False,
        "directAccessGrantsEnabled": False,
        "serviceAccountsEnabled": True,
        "consentRequired": False,
        "fullScopeAllowed": False,
        "redirectUris": [],
        "webOrigins": [],
        **CLIENT_NEVER,
        "attributes": {
            **CLIENT_ATTRIBUTES_NEVER,
            "access.token.lifespan": str(SERVICE_TOKEN_LIFESPAN_S),
            "backchannel.logout.url": "",
            "post.logout.redirect.uris": "",
        },
    }


def service_audience_mapper() -> dict[str, Any]:
    """Protocol mapper that puts the service audience into the access token."""
    return {
        "name": SERVICE_AUDIENCE_MAPPER_NAME,
        "protocol": "openid-connect",
        "protocolMapper": "oidc-audience-mapper",
        "config": {
            "included.custom.audience": SERVICE_AUDIENCE,
            "id.token.claim": "false",
            "access.token.claim": "true",
        },
    }


def find_service_client(admin: KeycloakAdmin, config: IdpConfig, name: str) -> dict[str, Any] | None:
    """The service identity's client as Keycloak stores it, or ``None``."""
    _s, _h, found = admin.request("GET", f"/{REALM}/clients", query={"clientId": service_client_id(name)})
    return found[0] if found else None


def service_client_names(admin: KeycloakAdmin, config: IdpConfig) -> list[str]:
    """Names of the service identities that exist in the realm (clients ``coa-mcp-service-<name>``)."""
    _s, _h, clients = admin.request("GET", f"/{REALM}/clients")
    names = []
    for client in clients or []:
        client_id = str(client.get("clientId", ""))
        name = client_id[len(SERVICE_CLIENT_PREFIX) :]
        if client_id.startswith(SERVICE_CLIENT_PREFIX) and _SERVICE_NAME.fullmatch(name):
            names.append(name)
    return sorted(names)


def ensure_service_client(admin: KeycloakAdmin, config: IdpConfig, name: str) -> tuple[str, bool]:
    """Create the service identity's client or re-apply its settings. Returns ``(internal id, created)``.

    A new client is disabled. Re-applying never changes the secret and never changes
    whether the client is enabled: enabling is its own operator action.
    """
    desired = service_client_settings(name)
    current = find_service_client(admin, config, name)
    if current is None:
        _s, headers, _b = admin.request("POST", f"/{REALM}/clients", desired)
        internal_id, created = _created_id(headers), True
    else:
        internal_id, created = str(current["id"]), False
        merged = {
            **current,
            **desired,
            "enabled": current.get("enabled", False),
            "attributes": {**current.get("attributes", {}), **desired["attributes"]},
        }
        admin.request("PUT", f"/{REALM}/clients/{internal_id}", merged)

    _keep_only_service_scopes(admin, internal_id)
    assert_protocol_mappers(admin, internal_id, {SERVICE_AUDIENCE_MAPPER_NAME: service_audience_mapper()})
    return internal_id, created


def _keep_only_service_scopes(admin: KeycloakAdmin, internal_id: str) -> None:
    """A caller can ask for no extra scope, and of the default scopes only the one that carries ``sub`` stays.

    No e-mail, no profile, no roles in a service token. After every update of the client,
    not only when it is created: Keycloak puts its ``service_account`` scope back on a
    client it is told has a service account, and with it the caller's address and host
    name in every token (measured against 26.8.2).
    """
    for kind in ("optional-client-scopes", "default-client-scopes"):
        scopes_path = f"/{REALM}/clients/{internal_id}/{kind}"
        _s, _h, scopes = admin.request("GET", scopes_path)
        for scope in scopes or []:
            if kind == "default-client-scopes" and scope.get("name") in SERVICE_DEFAULT_SCOPES_KEPT:
                continue
            admin.request("DELETE", f"{scopes_path}/{scope['id']}")


def service_account_subject(admin: KeycloakAdmin, config: IdpConfig, internal_id: str) -> str:
    """The ``sub`` of the tokens the client gets: the id of its service-account user."""
    _s, _h, user = admin.request("GET", f"/{REALM}/clients/{internal_id}/service-account-user")
    subject = str((user or {}).get("id") or "")
    if not subject:
        raise IdpError("the service identity's client has no service account")
    return subject


def _client_secret(admin: KeycloakAdmin, config: IdpConfig, internal_id: str, method: str, what: str) -> str:
    """Read (GET) or replace (POST) a confidential client's secret."""
    _s, _h, credential = admin.request(method, f"/{REALM}/clients/{internal_id}/client-secret")
    secret = str((credential or {}).get("value") or "")
    if not secret:
        raise IdpError(f"the identity provider returned no secret for the {what}")
    return secret


def read_service_client_secret(admin: KeycloakAdmin, config: IdpConfig, internal_id: str) -> str:
    """The client's current secret. The caller stores it; it must not be logged or returned."""
    return _client_secret(admin, config, internal_id, "GET", "service identity's client")


def rotate_service_client_secret(admin: KeycloakAdmin, config: IdpConfig, internal_id: str) -> str:
    """Replace the client's secret and return the new one. The old one stops working at once."""
    return _client_secret(admin, config, internal_id, "POST", "service identity's client")


def set_service_client_enabled(admin: KeycloakAdmin, config: IdpConfig, name: str, enabled: bool) -> str | None:
    """Enable or disable the client. Returns its internal id, or ``None`` when there is no such client."""
    current = find_service_client(admin, config, name)
    if current is None:
        return None
    internal_id = str(current["id"])
    admin.request("PUT", f"/{REALM}/clients/{internal_id}", {**current, "enabled": enabled})
    # The update is one more occasion on which the provider re-attaches its own scope.
    _keep_only_service_scopes(admin, internal_id)
    return internal_id


def delete_service_client(admin: KeycloakAdmin, config: IdpConfig, name: str) -> bool:
    """Delete the client (and with it its service account). Returns False when there was none."""
    current = find_service_client(admin, config, name)
    if current is None:
        return False
    admin.request("DELETE", f"/{REALM}/clients/{current['id']}")
    return True


def service_token_endpoint(config: IdpConfig) -> str:
    """Where the service identity asks for its token: the realm's token endpoint behind the entry."""
    return f"{config.public_issuer()}/protocol/openid-connect/token"


# ── login clients (confidential clients of applications that share the realm) ──


@dataclass(frozen=True)
class LoginClient:
    """A confidential client through which an application's back end signs users in.

    Authorization Code with PKCE (S256) and a client secret; no password grant, no
    implicit flow, no service account. Redirect URIs are exact and https.

    Attributes:
        client_id: Keycloak client id, e.g. ``launchpad-web``.
        redirect_uris: Exact redirect URIs (``https://host[:port]/path``).
        post_logout_redirect_uris: Exact URIs the browser may land on after logout.
        backchannel_logout_uri: Exact https URI of the application's back end to which the
            identity provider posts a signed logout token when a session of one of its users
            ends (OIDC Back-Channel Logout 1.0). ``None``: the application is not told. The
            identity provider must be able to reach that address and to verify its certificate.
        audience: Added to the ``aud`` of the client's access tokens, so that a
            verifier configured for exactly this value accepts them and every other
            verifier refuses them. ``None``: no audience is added.
        optional_audiences: Audiences the client's back end may ask for, each by a scope of
            the same name: an access token carries one only when the token request names
            that scope (``scope=openid email profile <audience>``). Without it the token is
            as if the audience did not exist. For a verifier that must refuse the tokens the
            client hands out by default.
        access_token_lifespan_s: Lifetime of the client's access tokens.
        session_max_lifespan_s: How long after a sign-in the client's refresh tokens stop
            working whatever their use (``client.session.max.lifespan``). The idle limit is
            ``LOGIN_SESSION_S`` for every login client and is not a setting. Not part of an
            operator's document: only a client the deployment declares names it.
        groups: Put the user's group names into the ``groups`` claim. A verifier that
            maps groups to roles then gives a token of this client what the user's
            groups give (administrators included), so it is off unless asked for.
        home_uri: Exact https URI of the application's own page. The provider shows it as
            the "back" link on a page of its own that ends a sign-in without a redirect
            (an application that waits for approval). ``None``: no link. Only the client
            the deployment declares has one; it is not a redirect URI and no code or token
            is ever sent there.
    """

    client_id: str
    redirect_uris: tuple[str, ...]
    post_logout_redirect_uris: tuple[str, ...] = ()
    backchannel_logout_uri: str | None = None
    audience: str | None = None
    access_token_lifespan_s: int = LOGIN_ACCESS_TOKEN_LIFESPAN_S
    groups: bool = False
    optional_audiences: tuple[str, ...] = ()
    session_max_lifespan_s: int = LOGIN_SESSION_S
    home_uri: str | None = None

    def _check_audience(self, audience: Any, what: str) -> None:
        _check_login_name(audience, what)
        # A token that carried one of these would pass as a token of COA's own public
        # client (or of a browser client under a reserved id), of a service identity or of the
        # account pages.
        if (
            audience in (DEFAULT_CLIENT_ID, *RESERVED_CLIENT_IDS, SERVICE_AUDIENCE, *BUILT_IN_CLIENTS)
            or audience.startswith(SERVICE_CLIENT_PREFIX)
            or audience == self.client_id
        ):
            raise ValueError(f"{what} {audience!r} is reserved")

    def __post_init__(self) -> None:
        """Reject a client id, URI, audience or lifetime outside what a login client may have."""
        _check_login_client_id(self.client_id)
        if not self.redirect_uris:
            raise ValueError("redirectUris must name at least one URI")
        for name, uris in (
            ("redirectUris", self.redirect_uris),
            ("postLogoutRedirectUris", self.post_logout_redirect_uris),
        ):
            if len(uris) > _LOGIN_URI_LIMIT:
                raise ValueError(f"{name} holds more than {_LOGIN_URI_LIMIT} URIs")
            if len(set(uris)) != len(uris):
                raise ValueError(f"{name} names a URI twice")
            for uri in uris:
                _check_exact_https_uri(uri, name)
        if self.backchannel_logout_uri is not None:
            _check_exact_https_uri(self.backchannel_logout_uri, "backchannelLogoutUri")
        if self.home_uri is not None:
            _check_exact_https_uri(self.home_uri, "the application's own page")
        if self.audience is not None:
            self._check_audience(self.audience, "audience")
        if not isinstance(self.optional_audiences, tuple) or len(self.optional_audiences) > _OPTIONAL_AUDIENCE_LIMIT:
            raise ValueError(f"optionalAudiences must be a list of at most {_OPTIONAL_AUDIENCE_LIMIT} names")
        if len(set(self.optional_audiences)) != len(self.optional_audiences):
            raise ValueError("optionalAudiences names an audience twice")
        for optional in self.optional_audiences:
            self._check_audience(optional, "optional audience")
            if optional == self.audience:
                # It would be on every token anyway, and the scope would promise a separation that is not there.
                raise ValueError(f"optional audience {optional!r} is the client's default audience")
            if optional in KEYCLOAK_SCOPE_NAMES:
                raise ValueError(f"optional audience {optional!r} is the name of one of the provider's own scopes")
        low, high = _LOGIN_ACCESS_TOKEN_LIFESPAN_RANGE_S
        lifespan = self.access_token_lifespan_s
        if isinstance(lifespan, bool) or not isinstance(lifespan, int) or not low <= lifespan <= high:
            raise ValueError(f"accessTokenLifespanSeconds must be an integer from {low} to {high}")
        longest = self.session_max_lifespan_s
        if (
            isinstance(longest, bool)
            or not isinstance(longest, int)
            or not LOGIN_SESSION_S <= longest <= LAUNCHPAD_SESSION_MAX_S
        ):
            # Never below the idle limit (it would be the idle limit), never above what the
            # console's client is given: the realm's own maximum.
            raise ValueError(
                f"the session's maximum must be from {LOGIN_SESSION_S} to {LAUNCHPAD_SESSION_MAX_S} seconds"
            )
        if not isinstance(self.groups, bool):
            raise ValueError("groups must be true or false")


def _check_login_name(value: Any, what: str) -> None:
    if not isinstance(value, str) or not _LOGIN_NAME.fullmatch(value):
        raise ValueError(f"{what} must be 3 to 40 characters: a lower-case letter, then a-z, 0-9 or '-'")


def _check_login_client_id(client_id: Any) -> None:
    """Refuse an id that is malformed, or that a built-in client or a service identity has or could have."""
    _check_login_name(client_id, "clientId")
    if client_id in BUILT_IN_CLIENTS or client_id.startswith(SERVICE_CLIENT_PREFIX):
        raise ValueError(f"clientId {client_id!r} is reserved")


def _check_https_origin(value: Any, what: str) -> None:
    """Accept ``https://host[:port]`` and nothing else: no path, no user, no wildcard."""
    parsed = urllib.parse.urlsplit(value) if isinstance(value, str) else None
    try:
        port_ok = parsed is not None and (parsed.port is None or 0 < parsed.port < 65536)
    except ValueError:
        port_ok = False
    if (
        parsed is None
        or not port_ok
        or parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
        or any(c in value for c in "*+ \\\t\r\n")
        or value != value.strip()
        or value.endswith(":")
    ):
        raise ValueError(f"{what} must be https://host[:port] only, got {value!r}")


def _check_exact_https_uri(value: Any, what: str) -> None:
    """Accept ``https://host[:port]/path`` and nothing a redirect could be bent with."""
    problem = None
    if not isinstance(value, str) or not value or len(value) > 512:
        problem = "is not a URI of at most 512 characters"
    elif any(c in value for c in "*\\") or any(ord(c) <= 0x20 or ord(c) == 0x7F for c in value):
        problem = "contains a wildcard, a backslash, a space or a control character"
    else:
        parsed = urllib.parse.urlsplit(value)
        if parsed.scheme != "https":
            problem = "is not https"
        elif not parsed.hostname or "@" in parsed.netloc:
            problem = "has no host, or carries user information"
        elif not parsed.path.startswith("/"):
            problem = "has no path (end an origin with '/')"
        elif parsed.query or parsed.fragment or "#" in value or "?" in value:
            problem = "carries a query or a fragment"
    if problem:
        raise ValueError(f"{what}: {value!r} {problem}; an entry must be exactly https://host[:port]/path")


_LOGIN_CLIENT_KEYS = {
    "clientId",
    "redirectUris",
    "postLogoutRedirectUris",
    "backchannelLogoutUri",
    "audience",
    "accessTokenLifespanSeconds",
    "groups",
    "optionalAudiences",
}


def login_client_from_document(document: dict[str, Any]) -> LoginClient:
    """Build a :class:`LoginClient` from the JSON shape operators and the deployment use.

    Raises:
        ValueError: A key is unknown or missing, or a value is not acceptable.
    """
    unknown = sorted(set(document) - _LOGIN_CLIENT_KEYS)
    if unknown:
        raise ValueError(f"unknown login client setting(s): {', '.join(unknown)}")

    def uris(key: str) -> tuple[str, ...]:
        value = document.get(key) or []
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ValueError(f"{key} must be a list of URIs")
        return tuple(value)

    optional = document.get("optionalAudiences") or []
    if not isinstance(optional, list) or not all(isinstance(item, str) for item in optional):
        raise ValueError("optionalAudiences must be a list of names")
    client_id = document.get("clientId")
    _check_login_client_id(client_id)
    return LoginClient(
        client_id=str(client_id),
        redirect_uris=uris("redirectUris"),
        post_logout_redirect_uris=uris("postLogoutRedirectUris"),
        backchannel_logout_uri=document.get("backchannelLogoutUri"),
        audience=document.get("audience"),
        access_token_lifespan_s=document.get("accessTokenLifespanSeconds", LOGIN_ACCESS_TOKEN_LIFESPAN_S),
        groups=document.get("groups", False),
        optional_audiences=tuple(optional),
    )


def launchpad_login_client(origin: str, client_id: str = LAUNCHPAD_CLIENT_ID) -> LoginClient:
    """The Launchpad console's login client for the console's public origin.

    One redirect URI, the back end's callback; after logout the browser returns to the
    console; when a user's session ends at the identity provider the console's back end is
    told, so that its own session ends too. Its access tokens last fifteen minutes and carry
    the user's e-mail and groups. By default their audience is the delegated one: the token
    the console's back end sends along when an agent calls COA for a user. Asked for with the
    scope ``coa-console`` the token also names the console audience: the one the back end
    puts on the requests of COA's pages, which the entry accepts and nothing else does.
    Its refresh tokens keep the eight idle hours of every login client and may be renewed
    for as long as the person's session at the provider lasts (``LAUNCHPAD_SESSION_MAX_S``,
    the realm's maximum — see there).
    """
    _check_https_origin(origin, "the Launchpad origin")
    return LoginClient(
        client_id=client_id,
        redirect_uris=(f"{origin}{LAUNCHPAD_CALLBACK_PATH}",),
        post_logout_redirect_uris=(f"{origin}/",),
        backchannel_logout_uri=f"{origin}{LAUNCHPAD_BACKCHANNEL_LOGOUT_PATH}",
        audience=DELEGATED_AUDIENCE,
        access_token_lifespan_s=LOGIN_ACCESS_TOKEN_LIFESPAN_S,
        groups=True,
        optional_audiences=(CONSOLE_AUDIENCE,),
        session_max_lifespan_s=LAUNCHPAD_SESSION_MAX_S,
        home_uri=f"{origin}/",
    )


def login_client_settings(spec: LoginClient) -> dict[str, Any]:
    """Client representation of a login client: code flow with PKCE and a secret, nothing else."""
    return {
        "clientId": spec.client_id,
        "name": f"Login client: {spec.client_id}",
        "enabled": True,
        "protocol": "openid-connect",
        "publicClient": False,
        "clientAuthenticatorType": "client-secret",
        "standardFlowEnabled": True,
        "implicitFlowEnabled": False,
        "directAccessGrantsEnabled": False,
        "serviceAccountsEnabled": False,
        "consentRequired": False,
        # Realm and client roles stay out of the tokens, and with them the audience "account".
        "fullScopeAllowed": False,
        "redirectUris": sorted(spec.redirect_uris),
        # The code is exchanged by the application's back end; no browser calls the token endpoint.
        "webOrigins": [],
        **CLIENT_NEVER,
        # The one URL of its own a login client may have, and only as a link on the provider's
        # notice pages (LoginClient.home_uri); empty for every client that names none.
        "baseUrl": spec.home_uri or "",
        "attributes": {
            **CLIENT_ATTRIBUTES_NEVER,
            "pkce.code.challenge.method": "S256",
            "post.logout.redirect.uris": "##".join(sorted(spec.post_logout_redirect_uris)),
            # An empty value removes the attribute: a client that no longer names an address is no
            # longer notified. With an address, the token names the session that ended (``sid``).
            "backchannel.logout.url": spec.backchannel_logout_uri or "",
            "backchannel.logout.session.required": "true" if spec.backchannel_logout_uri else "",
            "access.token.lifespan": str(spec.access_token_lifespan_s),
            # The refresh token the back end holds is good for as long as the application's
            # own session can last and no longer (shorter than the realm's, never longer):
            # unused for eight hours it is dead, and so is every one of that sign-in once
            # the client's maximum has passed — eight hours too, except for the console's
            # client, which has the realm's (LAUNCHPAD_SESSION_MAX_S).
            "client.session.idle.timeout": str(LOGIN_SESSION_S),
            "client.session.max.lifespan": str(spec.session_max_lifespan_s),
            LOGIN_CLIENT_MARKER: "true",
        },
    }


def login_audience_mapper(audience: str) -> dict[str, Any]:
    """Protocol mapper that adds *audience* to the access token (not to the ID token)."""
    return {
        "name": LOGIN_AUDIENCE_MAPPER_NAME,
        "protocol": "openid-connect",
        "protocolMapper": "oidc-audience-mapper",
        "config": {
            "included.custom.audience": audience,
            "id.token.claim": "false",
            "access.token.claim": "true",
        },
    }


def optional_audience_scope(audience: str) -> dict[str, Any]:
    """The client scope through which a login client may ask for *audience*: that one mapper, nothing else."""
    return {
        "name": audience,
        "description": f"Adds the audience {audience} to an access token that asks for it",
        "protocol": "openid-connect",
        "attributes": {
            # Named in the token's ``scope``, so a verifier can see it was asked for; never
            # shown on a consent screen (there is none).
            "include.in.token.scope": "true",
            "display.on.consent.screen": "false",
            # Listed in the provider's metadata (``scopes_supported``): an application looks there
            # before it adds the scope to a sign-in, because asking for a scope the provider does
            # not know fails the whole sign-in.
            "include.in.openid.provider.metadata": "true",
            LOGIN_SCOPE_MARKER: "true",
        },
    }


def ensure_optional_audience_scope(admin: KeycloakAdmin, audience: str) -> str:
    """Create the scope for *audience* or bring it to what it must be. Returns its id.

    Raises:
        ValueError: A scope of that name exists that this module did not create.
    """
    desired = optional_audience_scope(audience)
    _s, _h, scopes = admin.request("GET", f"/{REALM}/client-scopes")
    found = next((scope for scope in scopes or [] if scope.get("name") == audience), None)
    if found is None:
        _s, headers, _b = admin.request("POST", f"/{REALM}/client-scopes", desired)
        scope_id = _created_id(headers)
    else:
        if (found.get("attributes") or {}).get(LOGIN_SCOPE_MARKER) != "true":
            raise ValueError(f"client scope {audience!r} exists in the realm and is not one of ours; it is left alone")
        scope_id = str(found["id"])
        merged = {**found, **desired, "attributes": {**(found.get("attributes") or {}), **desired["attributes"]}}
        admin.request("PUT", f"/{REALM}/client-scopes/{scope_id}", merged)
    assert_protocol_mappers(
        admin,
        scope_id,
        {LOGIN_AUDIENCE_MAPPER_NAME: login_audience_mapper(audience)},
        owner="client-scopes",
    )
    return scope_id


def _is_login_client(client: dict[str, Any]) -> bool:
    return (client.get("attributes") or {}).get(LOGIN_CLIENT_MARKER) == "true"


def _refuse_reserved_login_client_id(config: IdpConfig, client_id: str) -> None:
    """Refuse an id that belongs to the public client or the bootstrap account of this deployment."""
    if client_id in (config.client_id, config.bootstrap_client_id):
        raise ValueError(f"clientId {client_id!r} is reserved")


def find_login_client(admin: KeycloakAdmin, config: IdpConfig, client_id: str) -> dict[str, Any] | None:
    """The login client as Keycloak stores it, or ``None`` when there is no such client.

    Raises:
        ValueError: A client of that id exists and was not created as a login client.
    """
    _check_login_client_id(client_id)
    _refuse_reserved_login_client_id(config, client_id)
    _s, _h, found = admin.request("GET", f"/{REALM}/clients", query={"clientId": client_id})
    if not found:
        return None
    if not _is_login_client(found[0]):
        raise ValueError(f"client {client_id!r} exists in the realm and is not a login client; it is left alone")
    return dict(found[0])


def ensure_login_client(admin: KeycloakAdmin, config: IdpConfig, spec: LoginClient) -> tuple[str, bool]:
    """Create the login client or bring it to *spec*. Returns ``(internal id, created)``.

    Everything *spec* names is asserted: redirect URIs, lifetime, the audience, the
    optional audiences and the groups claim are replaced, not merged, so removing one from
    *spec* removes it from the client. What could loosen the client and no login client uses is asserted too
    (``CLIENT_NEVER``, ``CLIENT_ATTRIBUTES_NEVER``, no protocol mapper but its own).
    The secret is never changed here.

    Raises:
        ValueError: The client id or the audience collides with one this deployment uses,
            or a client of that id exists that this module did not create.
    """
    _refuse_reserved_login_client_id(config, spec.client_id)
    if spec.audience == config.client_id:
        raise ValueError(f"audience {spec.audience!r} is reserved")
    desired = login_client_settings(spec)
    current = find_login_client(admin, config, spec.client_id)
    if current is None:
        _s, headers, _b = admin.request("POST", f"/{REALM}/clients", desired)
        internal_id, created = _created_id(headers), True
    else:
        internal_id, created = str(current["id"]), False
        merged = {**current, **desired, "attributes": {**current.get("attributes", {}), **desired["attributes"]}}
        admin.request("PUT", f"/{REALM}/clients/{internal_id}", merged)

    # No scope can be asked for beyond the defaults and the optional audiences the spec
    # names (offline_access in particular cannot), and of the defaults only those that
    # identify the user stay. An optional audience is never a default: it would then be on
    # every token.
    wanted = {audience: ensure_optional_audience_scope(admin, audience) for audience in spec.optional_audiences}
    for kind in ("optional-client-scopes", "default-client-scopes"):
        scopes_path = f"/{REALM}/clients/{internal_id}/{kind}"
        _s, _h, scopes = admin.request("GET", scopes_path)
        attached = set()
        for scope in scopes or []:
            if kind == "default-client-scopes" and scope.get("name") in LOGIN_DEFAULT_SCOPES_KEPT:
                continue
            if kind == "optional-client-scopes" and wanted.get(str(scope.get("name"))) == str(scope["id"]):
                attached.add(str(scope["name"]))
                continue
            admin.request("DELETE", f"{scopes_path}/{scope['id']}")
        if kind == "optional-client-scopes":
            for audience, scope_id in wanted.items():
                if audience not in attached:
                    admin.request("PUT", f"{scopes_path}/{scope_id}")

    assert_protocol_mappers(
        admin,
        internal_id,
        {
            LOGIN_AUDIENCE_MAPPER_NAME: login_audience_mapper(spec.audience) if spec.audience else None,
            GROUP_MAPPER_NAME: group_mapper() if spec.groups else None,
            GROUP_PATH_MAPPER_NAME: group_path_mapper() if spec.groups else None,
        },
    )
    return internal_id, created


def login_client_optional_audiences(admin: KeycloakAdmin, internal_id: str) -> tuple[str, ...]:
    """The optional audiences a login client has, read back from its optional scopes."""
    _s, _h, scopes = admin.request("GET", f"/{REALM}/clients/{internal_id}/optional-client-scopes")
    _s, _h, known = admin.request("GET", f"/{REALM}/client-scopes")
    ours = {
        str(scope["id"]) for scope in known or [] if (scope.get("attributes") or {}).get(LOGIN_SCOPE_MARKER) == "true"
    }
    return tuple(sorted(str(scope["name"]) for scope in scopes or [] if str(scope["id"]) in ours))


def read_login_client_secret(admin: KeycloakAdmin, config: IdpConfig, internal_id: str) -> str:
    """The login client's current secret. The caller stores it; it must not be logged or returned."""
    return _client_secret(admin, config, internal_id, "GET", "login client")


def rotate_login_client_secret(admin: KeycloakAdmin, config: IdpConfig, internal_id: str) -> str:
    """Replace the login client's secret and return the new one. The old one stops working at once."""
    return _client_secret(admin, config, internal_id, "POST", "login client")


def delete_login_client(admin: KeycloakAdmin, config: IdpConfig, client_id: str) -> bool:
    """Delete the login client. Returns False when there was none."""
    current = find_login_client(admin, config, client_id)
    if current is None:
        return False
    admin.request("DELETE", f"/{REALM}/clients/{current['id']}")
    return True


def harden_default_clients(
    admin: KeycloakAdmin, realm: str, *, disable: tuple[str, ...], keep: tuple[str, ...] = ()
) -> dict[str, str]:
    """Switch off what the realm's built-in clients would otherwise allow.

    Clients named in *disable* are disabled. Every other client except those in *keep*
    stays enabled but loses the password grant, the implicit flow and its service
    account. Returns ``{clientId: "disabled" | "restricted" | "kept"}`` for the log.
    """
    _s, _h, clients = admin.request("GET", f"/{realm}/clients")
    outcome: dict[str, str] = {}
    for client in clients or []:
        client_id = str(client["clientId"])
        if client_id in keep:
            outcome[client_id] = "kept"
            continue
        desired = {**_NO_DIRECT_GRANTS, "enabled": client_id not in disable and bool(client.get("enabled", True))}
        outcome[client_id] = "disabled" if client_id in disable else "restricted"
        if any(client.get(key) != value for key, value in desired.items()):
            admin.request("PUT", f"/{realm}/clients/{client['id']}", {**client, **desired})
    return outcome


def harden_master_realm(admin: KeycloakAdmin, config: IdpConfig) -> None:
    """Lock down the realm that holds only the bootstrap service account.

    Brute-force protection on, registration off, and every built-in client that could
    sign a person in disabled. The bootstrap service account and the bearer-only
    clients that carry role definitions are left as they are.
    """
    admin.request("PUT", f"/{MASTER_REALM}", {"bruteForceProtected": True, "registrationAllowed": False})
    _s, _h, clients = admin.request("GET", f"/{MASTER_REALM}/clients")
    bearer_only = tuple(str(c["clientId"]) for c in clients or [] if c.get("bearerOnly"))
    harden_default_clients(
        admin,
        MASTER_REALM,
        disable=DISABLED_MASTER_CLIENTS,
        keep=(config.bootstrap_client_id, *bearer_only),
    )


def ensure_group(admin: KeycloakAdmin, config: IdpConfig, name: str) -> str:
    """Create a top-level group if missing. Returns its id.

    Raises:
        ValueError: The name contains a character the authorizer would split on or
            that Keycloak treats as a path separator.
    """
    if not name or any(c in name for c in " ,/"):
        raise ValueError(f"group name must be non-empty without spaces, commas or '/': {name!r}")
    path = f"/{REALM}/groups"
    _s, _h, found = admin.request("GET", path, query={"search": name, "exact": "true"})
    match = next((g for g in found or [] if g.get("name") == name), None)
    if match:
        return str(match["id"])
    _s, headers, _b = admin.request("POST", path, {"name": name})
    return _created_id(headers)


def find_group(admin: KeycloakAdmin, name: str) -> str | None:
    """The id of the top-level group *name*, or ``None`` when there is none."""
    _s, _h, found = admin.request("GET", f"/{REALM}/groups", query={"search": name, "exact": "true"})
    match = next((g for g in found or [] if g.get("name") == name), None)
    return str(match["id"]) if match else None


def find_user(admin: KeycloakAdmin, config: IdpConfig, email: str) -> dict[str, Any] | None:
    """Look a user up by exact e-mail."""
    _s, _h, found = admin.request("GET", f"/{REALM}/users", query={"email": email, "exact": "true"})
    return found[0] if found else None


def find_user_by_username(admin: KeycloakAdmin, config: IdpConfig, username: str) -> dict[str, Any] | None:
    """Look a user up by exact login name."""
    _s, _h, found = admin.request("GET", f"/{REALM}/users", query={"username": username, "exact": "true"})
    return found[0] if found else None


def normalize_username(username: str) -> str:
    """Lower-case and check a login name: an e-mail address, or a plain name without ``@``.

    Raises:
        ValueError: It is neither.
    """
    value = username.strip().lower()
    if "@" in value:
        return normalize_email(value)
    if not _USERNAME.fullmatch(value):
        raise ValueError(
            "a login name that is not an e-mail address must be 3 to 32 characters: a lower-case letter or a "
            f"digit, then a-z, 0-9, '.', '_' or '-'; got {username!r}"
        )
    return value


def normalize_account_name(username: Any) -> str:
    """Lower-case and check the login name of an ordinary account: a plain name, never an e-mail address.

    An account's login name and its address are two things: the name is what the person
    types and never changes; the address can be given later, or replaced. (The first
    administrator's rules, :func:`first_administrator`, also take an address as the login
    name; accounts opened by ``add-user`` do not.)

    Raises:
        ValueError: It is missing, an e-mail address, malformed, or a name Keycloak keeps for
            a client's service account.
    """
    if not isinstance(username, str) or not username.strip():
        raise ValueError(
            'a login name is required ("username"): 3 to 32 characters, a lower-case letter or a digit, '
            "then a-z, 0-9, '.', '_' or '-'. An e-mail address is optional (\"email\") and is not the login name"
        )
    value = username.strip().lower()
    if "@" in value:
        raise ValueError(
            f"the login name must not be an e-mail address, got {username!r}: give a plain name as "
            '"username" and the address as "email"'
        )
    if not _USERNAME.fullmatch(value):
        raise ValueError(
            "a login name must be 3 to 32 characters: a lower-case letter or a digit, then a-z, 0-9, '.', '_' "
            f"or '-'; got {username!r}"
        )
    if value.startswith(SERVICE_ACCOUNT_USERNAME_PREFIX):
        raise ValueError(f"login names beginning with {SERVICE_ACCOUNT_USERNAME_PREFIX!r} are the provider's own")
    return value


def is_placeholder_email(email: str) -> bool:
    """Whether *email* is in the domain of the addresses :func:`placeholder_email` makes up."""
    return email.strip().lower().endswith(f"@{REALM}.{PLACEHOLDER_EMAIL_TLD}")


def find_account(
    admin: KeycloakAdmin, config: IdpConfig, *, username: str | None = None, email: str | None = None
) -> dict[str, Any] | None:
    """Look an account up by its login name or by its address: exactly one of the two.

    Raises:
        ValueError: Neither or both were given, or the one given is malformed.
    """
    if (username is None) == (email is None):
        raise ValueError('name the account by its login name ("username") or by its address ("email"), one of the two')
    if username is not None:
        return find_user_by_username(admin, config, normalize_username(username))
    assert email is not None  # noqa: S101 - narrowed by the check above
    return find_user(admin, config, normalize_email(email))


def placeholder_email(username: str) -> str:
    """The address of an account whose operator named a login name and no e-mail.

    ``<login name>@<realm>.invalid``: every account has an address, because COA and the
    Launchpad console both identify a signed-in person by the ``email`` claim and refuse a
    token without one. This one is unique to the account, can be marked verified without
    vouching for anybody's mailbox (the domain cannot exist), and can be replaced by a real
    address later without touching the login name.
    """
    return f"{username}@{REALM}.{PLACEHOLDER_EMAIL_TLD}"


def account_update(user: dict[str, Any], **changes: Any) -> dict[str, Any]:
    """What an update of an existing account sends: the account as it was read, with *changes*, without ``enabled``.

    Whether an account may sign in is written in one place, :func:`set_user_enabled`. An update
    that does not name ``enabled`` leaves it as it is at the provider (checked against the
    image: a disabled account stays disabled through such an update, and through a password
    reset). Sending back the value that was read would switch a person on again who was
    disabled between the read and the write.

    Raises:
        TypeError: ``enabled`` is named as a change.
    """
    if "enabled" in changes:
        raise TypeError("whether an account is enabled is written by set_user_enabled, not by an update")
    return {**{key: value for key, value in user.items() if key != "enabled"}, **changes}


def ensure_user(
    admin: KeycloakAdmin,
    config: IdpConfig,
    *,
    email: str,
    password: str | None,
    groups: tuple[str, ...] = (),
    temporary: bool = False,
    reset_password: bool = False,
    username: str | None = None,
) -> tuple[str, bool]:
    """Create the user if missing and add it to *groups*. Returns ``(user id, created)``.

    The login name is *username* when one is given, else the e-mail. An existing account
    is found by its login name; without *username*, by its e-mail, so that an account with
    a login name of its own is still the account its address names. With *username*, the
    account's address is brought to *email*.

    The password is set when the user is created, or when *reset_password* is true.
    An existing user's password is otherwise left alone, so re-running the
    initializer never undoes a password the user changed.

    Whether an existing account is enabled is **not** changed here, whatever else is asked
    for it (a new password, a group, an address, its marks repaired): a person who was
    disabled stays disabled until :func:`set_user_enabled` says otherwise.

    An account this creates may sign in (it is given the ``approved`` role, last, once its
    password is set). An account that exists **without** that role and **without an address**
    is somebody's application for an account, with a password that person chose: it is never
    taken over here, whatever the caller wanted the login name for. One that exists without
    the role but with an address is an account an administrator path made and whose mark is
    missing (the role was deleted, the account predates the role, an approval stopped half-way):
    naming it here is an operator vouching for it again, and it is given the role back.

    Raises:
        ValueError: The e-mail or the login name is malformed, the e-mail belongs to another
            account than the login name, the login name is held by an account that was not
            approved, or a password is needed and missing.
    """
    email = normalize_email(email)
    login = normalize_username(username) if username is not None else email
    by_email = find_user(admin, config, email)
    user = find_user_by_username(admin, config, login) if username is not None else by_email
    if username is not None and by_email is not None and (user is None or by_email["id"] != user["id"]):
        # Two people must not end up sharing what COA takes as the principal.
        raise ValueError(f"the e-mail of {login!r} already belongs to another account")
    created = user is None
    regranted = False
    if user is None:
        if not password:
            raise ValueError("a password is required to create a user")
        _s, headers, _b = admin.request(
            "POST",
            f"/{REALM}/users",
            {"username": login, "email": email, "emailVerified": True, "enabled": True},
        )
        user_id = _created_id(headers)
    else:
        user_id = str(user["id"])
        if not registration.is_approved(admin, REALM, user_id):
            if not str(user.get("email") or "").strip():
                raise ValueError(
                    f"the login name {login!r} is held by an account that was never approved: an application "
                    "that waits for an administrator, with a password its applicant chose. It is not taken over. "
                    "Reject it in the console's Users page (or delete-user), then run this again; or approve it there"
                )
            regranted = True
        # An account that tried to sign in before its address was verified carries the
        # verification as a pending action; with the address vouched for here it is void.
        pending = list(user.get("requiredActions") or [])
        moved = username is not None and str(user.get("email") or "").lower() != email
        if moved or not user.get("emailVerified", False) or VERIFY_EMAIL_ACTION in pending:
            repaired = account_update(
                user,
                email=email if moved else user.get("email"),
                emailVerified=True,
                requiredActions=[action for action in pending if action != VERIFY_EMAIL_ACTION],
            )
            admin.request("PUT", f"/{REALM}/users/{user_id}", repaired)

    if created or reset_password:
        if not password:
            raise ValueError("a password is required to reset a user's password")
        admin.request(
            "PUT",
            f"/{REALM}/users/{user_id}/reset-password",
            {"type": "password", "value": password, "temporary": temporary},
        )
    if created or regranted:
        # Last of what makes the account usable: until here it could not sign in.
        registration.grant_approved(admin, REALM, user_id)

    for group in groups:
        group_id = ensure_group(admin, config, group)
        admin.request("PUT", f"/{REALM}/users/{user_id}/groups/{group_id}")
    return user_id, created


def delete_user(
    admin: KeycloakAdmin, config: IdpConfig, email: str | None = None, *, username: str | None = None
) -> bool:
    """Delete a user, named by e-mail or by login name. Returns False when there was no such user."""
    user = find_account(admin, config, username=username, email=email)
    if user is None:
        return False
    admin.request("DELETE", f"/{REALM}/users/{user['id']}")
    return True


def set_user_enabled(
    admin: KeycloakAdmin, config: IdpConfig, email: str | None, enabled: bool, *, username: str | None = None
) -> bool:
    """Enable or disable a user, named by e-mail or by login name. Returns False when there was no such user.

    Disabling also ends the user's sessions in every application of the realm: a disabled
    account cannot sign in or refresh, and the sessions it already has are closed rather
    than left to run out.
    """
    user = find_account(admin, config, username=username, email=email)
    if user is None:
        return False
    if bool(user.get("enabled", True)) != enabled:
        admin.request("PUT", f"/{REALM}/users/{user['id']}", {**user, "enabled": enabled})
    if not enabled:
        admin.request("POST", f"/{REALM}/users/{user['id']}/logout")
    return True


def describe_user(
    admin: KeycloakAdmin, config: IdpConfig, email: str | None = None, *, username: str | None = None
) -> dict[str, Any] | None:
    """What an application needs to know about an account: which one it is, whether it can sign in, its groups.

    The account is named by e-mail or by login name; the answer carries both. ``id`` is the
    account's number at the identity provider, the ``sub`` of its tokens. An address that
    was deleted and opened again is another account with another number, which is how an
    application that keyed a person by ``sub`` tells the two apart.
    """
    user = find_account(admin, config, username=username, email=email)
    if user is None:
        return None
    _s, _h, groups = admin.request("GET", f"/{REALM}/users/{user['id']}/groups")
    return {
        "id": str(user["id"]),
        "username": str(user.get("username") or ""),
        "email": str(user.get("email") or ""),
        "enabled": bool(user.get("enabled", True)),
        "emailVerified": bool(user.get("emailVerified", False)),
        # False: an application nobody approved yet; it cannot sign in whatever else is set.
        "approved": registration.is_approved(admin, REALM, str(user["id"])),
        "groups": sorted(str(group["name"]) for group in groups or []),
        # The same groups by full path: a group nested under another has the same name as a
        # top-level one and another path. What decides by a group reads this.
        "groupPaths": sorted(str(group.get("path") or f"/{group['name']}") for group in groups or []),
    }


def remove_user_from_group(admin: KeycloakAdmin, config: IdpConfig, login: str, group: str) -> bool:
    """Take a user, named by login name, out of a group. Returns False when the user or the group does not exist."""
    user = find_user_by_username(admin, config, normalize_username(login))
    if user is None:
        return False
    _s, _h, found = admin.request("GET", f"/{REALM}/groups", query={"search": group, "exact": "true"})
    match = next((g for g in found or [] if g.get("name") == group), None)
    if match is None:
        return False
    admin.request("DELETE", f"/{REALM}/users/{user['id']}/groups/{match['id']}")
    return True


def normalize_email(email: str) -> str:
    """Lower-case and sanity-check an e-mail address (Keycloak stores it lower-cased)."""
    value = email.strip().lower()
    local, _, domain = value.partition("@")
    if not local or not domain or " " in value or "@" in domain:
        raise ValueError(f"not an e-mail address: {email!r}")
    return value


def generate_password(length: int = 24) -> str:
    """A random password that satisfies the realm policy (letters and digits)."""
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


# ── top level ────────────────────────────────────────────────────────────────


def wait_until_ready(config: IdpConfig, timeout_s: float = 300.0, interval_s: float = 5.0) -> None:
    """Block until Keycloak serves the ``master`` realm, or raise after *timeout_s*."""
    deadline = time.monotonic() + timeout_s
    url = f"{config.base_url}/realms/master"
    context = ssl.create_default_context(cafile=config.ca_file) if url.startswith("https://") else None
    last = "no attempt"
    while True:
        try:
            with urllib.request.urlopen(url, timeout=_HTTP_TIMEOUT_S, context=context) as resp:  # noqa: S310  # nosec B310
                if resp.status == 200:
                    return
                last = f"HTTP {resp.status}"
        except urllib.error.HTTPError as exc:
            last = f"HTTP {exc.code}"
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last = str(exc)
        if time.monotonic() >= deadline:
            raise IdpError(f"identity provider not ready after {timeout_s:.0f}s at {url}: {last}")
        time.sleep(interval_s)


def first_administrator(config: IdpConfig, username: str | None, email: str | None) -> tuple[str, str]:
    """Login name and e-mail of the first administrator, from what the deployment gave.

    A login name alone (``admin``): the address is :func:`placeholder_email`. An e-mail
    alone: it is the login name too, as for every account ``add-user`` creates. Both: as given.

    Raises:
        ValueError: Neither is given, or one of them is malformed.
    """
    username = (username or "").strip()
    email = (email or "").strip()
    if not username and not email:
        raise ValueError("the first administrator needs a login name or an e-mail address")
    address = normalize_email(email) if email else None
    login = normalize_username(username) if username else str(address)
    return login, address or placeholder_email(login)


def initialize(
    config: IdpConfig,
    *,
    admin_password: str,
    admin_username: str | None = None,
    admin_email: str | None = None,
    reset_admin_password: bool = False,
    previous_admin: str | None = None,
    admin: KeycloakAdmin | None = None,
) -> dict[str, Any]:
    """Bring the identity provider to the state COA needs. Safe to run repeatedly.

    Args:
        config: Where the provider is and what it must look like.
        admin_password: The first administrator's initial password; used only when the
            user is created or reset. It is temporary: the first sign-in asks for a new one.
        admin_username: The first administrator's login name (``admin``).
        admin_email: Their e-mail. One of the two is required; see :func:`first_administrator`.
        reset_admin_password: Set the password even if the user exists.
        previous_admin: Login name of the administrator of the previous run, if it changed;
            that user is removed from the admin group.
        admin: An Admin API client to reuse.

    Returns:
        A summary without secrets: the values that go into ``oidcSettings`` and
        ``claimsMappings``, and what this run created.
    """
    login, address = first_administrator(config, admin_username, admin_email)
    admin = admin or KeycloakAdmin(config)
    realm_created = ensure_realm(admin, config)
    ensure_user_profile(admin, config)
    # The role an account needs to sign in, and the flows that ask for it. Before any account
    # is created below, and before the registration page can open (the last step).
    gate = registration.install_gate(admin, REALM, frame=PAGE_FRAME)
    ensure_client(admin, config)
    # Login clients the deployment declares (the Launchpad console's). Those an operator
    # added with ensure-login-client are not listed here and are not re-applied; the
    # hardening below still asserts on them that no password or implicit grant is on.
    for spec in config.login_clients:
        ensure_login_client(admin, config, spec)
    # Service identities are clients of this realm too, and the hardening below would switch
    # their service accounts off - the one thing they exist for. They are left out of it and
    # their own settings are re-applied instead (secret and enabled state untouched).
    service_clients = service_client_names(admin, config)
    harden_default_clients(
        admin,
        REALM,
        disable=DISABLED_DEFAULT_CLIENTS,
        keep=(config.client_id, *(service_client_id(name) for name in service_clients)),
    )
    for name in service_clients:
        ensure_service_client(admin, config, name)
    harden_master_realm(admin, config)
    ensure_group(admin, config, config.admin_group)
    # With a console in the deployment its administrators' group exists from the first run,
    # and the first administrator is put in it: the person the deployment names can administer
    # the console without the built-in account approving them first.
    console_groups = (CONSOLE_ADMIN_GROUP,) if config.login_clients else ()
    new_console_groups = [group for group in console_groups if find_group(admin, group) is None]
    for group in console_groups:
        ensure_group(admin, config, group)
    admin_changed = bool(previous_admin and normalize_username(previous_admin) != login)
    user_id, user_created = ensure_user(
        admin,
        config,
        username=login,
        email=address,
        password=admin_password,
        groups=(config.admin_group,),
        # The initial password sits in Secrets Manager, where operators can read it: it only
        # gets the administrator in once, to choose a password nobody else has seen.
        temporary=True,
        reset_password=reset_admin_password,
    )
    # Put in **once**: when the account is made, when the group is made (an administrator that
    # existed before the console did), or when the deployment names somebody else. Not on every
    # run: who administers the console is what the group says, and an operator who took the
    # first administrator out of it is not overruled by the next deployment.
    console_admin_granted = bool(console_groups) and (user_created or bool(new_console_groups) or admin_changed)
    if console_admin_granted:
        for group in console_groups:
            admin.request("PUT", f"/{REALM}/users/{user_id}/groups/{ensure_group(admin, config, group)}")
    # When the administrator's login name is changed, the previous one stops being an
    # administrator, of COA and of the console alike. The account itself is kept: its grants
    # in COA are the owner's to remove.
    previous_admin_demoted = False
    previous_console_admin_demoted = False
    if previous_admin and admin_changed:
        previous_admin_demoted = remove_user_from_group(admin, config, previous_admin, config.admin_group)
        for group in console_groups:
            previous_console_admin_demoted = remove_user_from_group(admin, config, previous_admin, group)
    # Applications are decided in the Launchpad console: without one nobody could approve,
    # and the page stays closed. An operator's own switch (set-applications) is kept.
    registration.set_realm_attributes(
        admin, REALM, {registration.ATTRIBUTE_ENABLED: "true" if config.login_clients else "false"}
    )
    switch = registration.apply_registration_switch(admin, REALM)
    unclassified = registration.accounts_apart(admin, REALM, registration.approved_user_ids(admin, REALM)).named
    return {
        # "unclassified": accounts that cannot sign in and are not applications, each with why.
        # Nothing deletes or approves them by itself; an operator looks (add-user, delete-user).
        "applications": {**gate, **switch, "unclassified": unclassified},
        # The previous first administrator, when the deployment names another: taken out of the
        # COA administrators' group, and out of the console administrators' group.
        "previousAdminDemoted": previous_admin_demoted,
        "previousConsoleAdminDemoted": previous_console_admin_demoted,
        # Whether this run put the first administrator in the console administrators' group.
        "consoleAdminGranted": console_admin_granted,
        "issuer": config.public_issuer(),
        "clientId": config.client_id,
        "groupClaim": GROUP_CLAIM,
        "adminGroup": config.admin_group,
        "consoleAdminGroup": CONSOLE_ADMIN_GROUP if config.login_clients else None,
        "adminUsername": login,
        "adminEmail": address,
        "realmCreated": realm_created,
        "adminUserCreated": user_created,
        # False: somebody disabled the first administrator (disable-user). No run of this enables
        # the account again, with or without a new password; enable-user does.
        "adminEnabled": bool((find_user_by_username(admin, config, login) or {}).get("enabled", True)),
        "loginClients": [spec.client_id for spec in config.login_clients],
    }


# ── command line (local gate, break-glass) ───────────────────────────────────


def config_from_env(env: dict[str, str]) -> IdpConfig:
    """Build the configuration from ``IDP_*`` variables. Secrets come from the environment only."""
    extra = tuple(u.strip() for u in env.get("IDP_EXTRA_REDIRECT_URIS", "").split(",") if u.strip())
    # The Launchpad console's origin, when the deployment has one: its login client is
    # then part of the state every run asserts.
    launchpad_origin = env.get("IDP_LAUNCHPAD_ORIGIN", "").strip()
    login_clients = (
        (launchpad_login_client(launchpad_origin, env.get("IDP_LAUNCHPAD_CLIENT_ID") or LAUNCHPAD_CLIENT_ID),)
        if launchpad_origin
        else ()
    )
    return IdpConfig(
        base_url=env["IDP_BASE_URL"],
        entry_origin=env["IDP_ENTRY_ORIGIN"],
        bootstrap_client_id=env["IDP_BOOTSTRAP_CLIENT_ID"],
        bootstrap_client_secret=env["IDP_BOOTSTRAP_CLIENT_SECRET"],
        client_id=env.get("IDP_CLIENT_ID", DEFAULT_CLIENT_ID),
        admin_group=env.get("IDP_ADMIN_GROUP", DEFAULT_ADMIN_GROUP),
        extra_redirect_uris=extra,
        ca_file=env.get("IDP_CA_FILE") or None,
        login_clients=login_clients,
    )


def main() -> int:
    """Initialize from environment variables and print the summary as JSON.

    Takes no arguments on purpose: nothing secret can end up in a process list or
    a shell history. Required: ``IDP_BASE_URL``, ``IDP_ENTRY_ORIGIN``,
    ``IDP_BOOTSTRAP_CLIENT_ID``, ``IDP_BOOTSTRAP_CLIENT_SECRET``,
    ``IDP_ADMIN_PASSWORD``, and ``IDP_ADMIN_USERNAME`` or ``IDP_ADMIN_EMAIL`` (or both:
    the first administrator's login name and address). Optional: ``IDP_CLIENT_ID``, ``IDP_ADMIN_GROUP``,
    ``IDP_EXTRA_REDIRECT_URIS`` (comma separated), ``IDP_LAUNCHPAD_ORIGIN`` and
    ``IDP_LAUNCHPAD_CLIENT_ID`` (the Launchpad console's login client),
    ``IDP_CA_FILE``, ``IDP_WAIT_SECONDS``.
    """
    import os  # noqa: PLC0415
    import sys  # noqa: PLC0415

    env = dict(os.environ)
    try:
        config = config_from_env(env)
        wait_until_ready(config, timeout_s=float(env.get("IDP_WAIT_SECONDS", "300")))
        summary = initialize(
            config,
            admin_username=env.get("IDP_ADMIN_USERNAME"),
            admin_email=env.get("IDP_ADMIN_EMAIL"),
            admin_password=env["IDP_ADMIN_PASSWORD"],
        )
    except KeyError as exc:
        print(f"missing environment variable {exc.args[0]}", file=sys.stderr)  # noqa: T201
        return 2
    except (IdpError, ValueError) as exc:
        print(f"initialization failed: {exc}", file=sys.stderr)  # noqa: T201
        return 1
    print(json.dumps(summary, indent=2, sort_keys=True))  # noqa: T201
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
