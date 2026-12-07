"""The identity provider, behind an interface.

Contract: ``docs/cn/interfaces/users-and-ownership.md`` §9. Signing in is standard
OpenID Connect and lives in ``services/oidc.py`` — discovery, Authorization Code + PKCE,
the ID token, the refresh grant, the logout notification. This module holds the few things
providers do differently, as one adapter object chosen by ``Settings.oidc_provider``:

* which scopes a sign-in asks for;
* whether an ID token must say when the password was entered (``auth_time``);
* how — and whether — the console obtains a short-lived access token of the signed-in user
  for ONE audience: the data pages' token for COA's entry (``services/data_pages.py``) and
  the token an Agent's call to COA carries (``services/coa_delegation.py``);
* whether a person may still sign in at the provider (``services/idp_directory.py``).

Two adapters:

``keycloak`` (the default) is the provider this product deploys itself:
audiences are narrowed at the
refresh grant by an optional client scope, a refresh that names no optional scope yields
the delegated audience alone, and the identity stack's read-only function answers for a
person's standing.

``generic`` is any other standard provider. It signs people in and out and nothing more:
what a provider does not offer is absent, said so (``Capabilities.missing``), and not
compensated for. A provider with its own way of issuing audience-bound tokens gets an
adapter of its own here; no business code changes.
"""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass
from typing import Any, Protocol

from botocore.config import Config

from app.core.config import Settings, get_settings

logger = logging.getLogger("launchpad.oidc")

# What every sign-in asks for (``services/oidc.SCOPES`` is the same object).
SCOPES = "openid email profile"

PURPOSE_CONSOLE = "console"      # the data pages' token for COA's entry
PURPOSE_DELEGATED = "delegated"  # the token an Agent's call to COA carries for the user


@dataclass(frozen=True)
class AudienceRequest:
    """How to ask the provider for an access token of one audience at the refresh grant,
    and what the answer must look like."""

    scope: str
    audience: str
    # audiences the token may name besides `audience` (a token that never leaves the
    # console's own host may be accepted by a less powerful verifier as well)
    accompanying: frozenset[str] = frozenset()


@dataclass(frozen=True)
class AdminGroup:
    """The provider's group whose members administer the console, and the claim of the ID
    token that lists a person's groups.

    `value` is what that claim (and the directory) lists for a member: the group's full
    path at the bundled provider (`/launchpad-admins`), where a group of the same name
    nested under another group has another path and makes nobody an administrator; the
    name itself where a provider lists names."""

    name: str
    claim: str = "groups"
    value: str = ""

    @property
    def listed_as(self) -> str:
        return self.value or self.name


@dataclass(frozen=True)
class Standing:
    """A person at the provider: do they exist there, and may they sign in.

    `subject` is the provider's id of the account that holds the e-mail today, when the
    directory reports it; `groups` the person's groups there as the administrators' group
    is listed (full paths at the bundled provider), or None when the directory does not say;
    `group_names` the same groups by the bare names a token's `groups` claim lists (what COA
    names a group by), or None when the directory does not say.
    """

    exists: bool
    enabled: bool
    subject: str | None = None
    groups: frozenset[str] | None = None
    # the account's login name there, when the directory reports it
    username: str | None = None
    group_names: frozenset[str] | None = None

    @property
    def may_sign_in(self) -> bool:
        return self.exists and self.enabled

    def withdrawn(self, user: Any) -> str | None:
        """Why `user` may not sign in any more, or None while they may."""
        if not self.exists:
            return "no longer exists"
        if not self.enabled:
            return "disabled"
        # deleted and opened again under the same e-mail: a different person as far as
        # the console is concerned (accounts are keyed by the subject, never the e-mail)
        if self.subject and user.idp_subject and self.subject != user.idp_subject:
            return "replaced by another account with the same e-mail"
        return None


# What the product does without a capability; shown in the log, once, when a provider
# lacks it. One sentence each, for an operator.
CONSEQUENCES = {
    "console_token": "the data pages are unavailable (503 data_pages.not_supported): this "
                     "provider cannot issue the console a token for COA's entry",
    "delegated_token": "an Agent's call to COA carries no user token; COA sees the service "
                       "identity only",
    "directory": "disabling a person at the provider does not disable their console account "
                 "or end its /v1 access credentials; an administrator disables the account "
                 "in Users",
    "logout_notification": "a session ended at the provider keeps its console session until "
                           "that expires or the person signs out",
    "rp_logout": "signing out ends the console session only; the provider's own session stays",
    "reauthentication": "the console cannot make people enter their password again after a "
                        "console session's lifetime",
    "token_revocation": "a refresh token the console kept for a sign-in stays valid at the "
                        "provider until it expires there, after the console has forgotten "
                        "it (sign-out, a disabled or expired account)",
    "applications": "nobody applies for an account through the console: the sign-in page "
                    "offers no \"apply for an account\", and accounts are opened at the provider",
}


@dataclass(frozen=True)
class Capabilities:
    console_token: bool
    delegated_token: bool
    directory: bool
    logout_notification: bool
    rp_logout: bool
    reauthentication: bool
    token_revocation: bool
    # people may apply for an account on the provider's own page, and an administrator
    # decides the applications in Users (`services/idp_applications.py`)
    applications: bool = False

    def missing(self) -> dict[str, str]:
        """The capabilities this provider lacks, each with what follows from it."""
        return {name: text for name, text in CONSEQUENCES.items() if not getattr(self, name)}


class IdentityProvider(Protocol):
    name: str
    requires_auth_time: bool

    def capabilities(self, settings: Settings, metadata: Any) -> Capabilities: ...

    def has_directory(self, settings: Settings) -> bool: ...

    def sign_in_scopes(self, settings: Settings, metadata: Any) -> str: ...

    def audience_request(self, purpose: str, settings: Settings) -> AudienceRequest | None: ...

    def stale_sign_in(self, purpose: str, granted_scopes: frozenset[str],
                      settings: Settings) -> bool: ...

    def standing(self, email: str, settings: Settings, *,
                 client: Any = None) -> Standing | None: ...

    def token_lapsed(self, description: str | None) -> bool: ...

    def registration_request(self, settings: Settings) -> dict[str, str] | None: ...

    def admin_group(self, settings: Settings) -> AdminGroup | None: ...

    def applications(self, payload: dict[str, Any], settings: Settings, *,
                     client: Any = None) -> dict[str, Any]: ...


class ApplicationsUnavailable(Exception):
    """The provider's applications function could not be asked (not configured, the call
    failed, the answer is not one)."""


class DataGrantsUnavailable(ApplicationsUnavailable):
    """The provider's applications function answered, and what it could not do is ask the
    data service about the person's grants (`coa/idp/init/grants.py` `GrantsUnavailable`):
    the provider is up, the data service is being updated or cannot be reached. A kind of
    "not available" — every caller that knows no better treats it as that."""


class ApplicationRefused(Exception):
    """The provider's applications function refused the request; the text is its own."""


# The error type the function reports when it could not have the data service take a
# person's grants back (the class name of `coa/idp/init/grants.py` `GrantsUnavailable`,
# pinned there by `coa/idp/tests/test_account_grants.py`). The type, never the sentence.
_GRANTS_UNAVAILABLE = "GrantsUnavailable"


# ── Keycloak: the provider this product deploys ──────────────────────────────

# One attempt, bounded: the periodic pass asks again, and a hung call must not hold a
# thread for botocore's default minute.
_CLIENT_CONFIG = Config(connect_timeout=5, read_timeout=20, retries={"total_max_attempts": 1})


def _lambda_client() -> Any:
    # imported here: services.workspace reads settings and the ledger at import time
    from app.services.workspace import default_workspace_context

    return default_workspace_context().client(
        "lambda", cache_token="idp-directory", config=_CLIENT_CONFIG
    )


class KeycloakProvider:
    """The bundled provider (COA's identity stack)."""

    name = "keycloak"
    # the provider was asked for `max_age`; a token that does not say when the password
    # was entered is not accepted on trust
    requires_auth_time = True
    # The one audience COA's dedicated service accepts a user token for. Its
    # mapper sits on the `launchpad-web` client itself, so a refresh that names the
    # sign-in's own scopes — and no optional client scope — yields exactly this audience.
    DELEGATED_AUDIENCE = "coa-mcp-delegated"
    # The audience COA's entry accepts a console user's token for;
    # the optional client scope `Settings.coa_console_scope` adds it.
    CONSOLE_AUDIENCE = "coa-console"

    def capabilities(self, settings: Settings, metadata: Any) -> Capabilities:
        return Capabilities(
            console_token=bool(settings.coa_console_scope),
            delegated_token=True,
            directory=self.has_directory(settings),
            logout_notification=True,
            rp_logout=True,
            reauthentication=True,
            token_revocation=True,
            applications=bool(self.applications_function(settings)),
        )

    def has_directory(self, settings: Settings) -> bool:
        return bool(settings.oidc_directory_function)

    # What Keycloak says (`error_description` of `invalid_grant`) when it refuses a refresh
    # token because THAT TOKEN is past its life there — unused for the client's idle time,
    # or its sign-in past the session's maximum — and for nothing else: measured on the
    # platform's image (docs/cn/interfaces/api-access.md §8). The first is said of a token
    # past its own expiry; the second of one whose expiry is still ahead while the client's
    # part of the session is past the client's limits (seen when the limits were shortened
    # after the token was issued). The third is said when the person's session there is
    # alive but holds nothing of this client any more: Keycloak drops the client's part
    # once it answered the second, and when one of the client's tokens of that session is
    # revoked while another application keeps the session — the remaining tokens of the
    # client in it then get this answer. A session ended there (signed out, ended by an
    # administrator, the last application's token of it revoked, or past the provider's
    # own maximum while the token is not) is "Session not active"; a disabled person "User
    # disabled" — statements about the person, and Keycloak gives them BEFORE any of the
    # three when both apply (measured).
    LAPSED_TOKEN = frozenset({
        "Token is not active", "Client session not active",
        "Session doesn't have required client",
    })

    def token_lapsed(self, description: str | None) -> bool:
        """Whether a refused refresh says only that this one token ran out. Anything else
        — and anything unknown — is taken as a statement about the person's session."""
        return description in self.LAPSED_TOKEN

    def sign_in_scopes(self, settings: Settings, metadata: Any) -> str:
        """The console's own scopes and, where the data pages are configured, the optional
        client scope that lets a later refresh obtain a token for COA's entry. The provider
        refuses a sign-in that names a scope it does not know — for everybody — so the
        scope is asked for only while the provider's own metadata lists it: a console
        updated before its provider keeps signing people in, and the data pages say what
        is missing."""
        extra = settings.coa_console_scope
        if not extra:
            return SCOPES
        if extra not in metadata.scopes_supported:
            logger.info("oidc: the provider does not list the scope %s — signing in without "
                        "it (no data pages)", extra)
            return SCOPES
        return f"{SCOPES} {extra}"

    def audience_request(self, purpose: str, settings: Settings) -> AudienceRequest | None:
        if purpose == PURPOSE_DELEGATED:
            return AudienceRequest(scope=SCOPES, audience=self.DELEGATED_AUDIENCE)
        if purpose == PURPOSE_CONSOLE and settings.coa_console_scope:
            return AudienceRequest(
                scope=f"{SCOPES} {settings.coa_console_scope}",
                audience=self.CONSOLE_AUDIENCE,
                # the turn's audience sits on the client itself and comes along; the
                # service behind it accepts less than COA's entry does, for the same person
                accompanying=frozenset({self.DELEGATED_AUDIENCE}),
            )
        return None

    def stale_sign_in(self, purpose: str, granted_scopes: frozenset[str],
                      settings: Settings) -> bool:
        """A token for the wrong audience: is it because this sign-in is older than the
        console's access to the data service? Its refresh token was then never granted
        the scope, and the provider answers the refresh without it, silently (measured on
        Keycloak 26) — signing in once more is all it takes. Not so when the scope WAS
        granted (it adds no, or another, audience) or the provider has no such scope:
        nothing a new sign-in would change."""
        wanted = settings.coa_console_scope
        if purpose != PURPOSE_CONSOLE or not wanted or wanted in granted_scopes:
            return False
        from app.services import oidc

        try:
            return wanted in oidc.provider(settings).scopes_supported
        except oidc.OidcError:
            # cannot be asked right now: the person is told to sign in again, and that
            # sign-in tells them about the outage
            return True

    def standing(self, email: str, settings: Settings, *,
                 client: Any = None) -> Standing | None:
        """The person's standing, from the identity stack's read-only function (`get-user`,
        by e-mail), invoked through the AWS API with the host's role — no network path to
        the provider's admin interface is needed. None when it could not be learned."""
        if not self.has_directory(settings):
            return None
        try:
            response = (client or _lambda_client()).invoke(
                FunctionName=settings.oidc_directory_function,
                InvocationType="RequestResponse",
                Payload=json.dumps({"action": "get-user", "email": email}).encode("utf-8"),
            )
            if response.get("FunctionError"):
                raise ValueError(f"the function reported {response['FunctionError']}")
            answer = json.loads(response["Payload"].read())
            exists, enabled = answer["exists"], answer.get("enabled", False)
            if not isinstance(exists, bool) or not isinstance(enabled, bool):
                raise ValueError("exists / enabled are not booleans")
            subject = answer.get("id")
            login = answer.get("username")
            # Full paths, not names: a nested group of the administrators' group's name is
            # another group. A function that does not report paths (an older one) says nothing.
            listed = answer.get("groupPaths")
            groups = (
                frozenset(name for name in listed if isinstance(name, str))
                if isinstance(listed, list) else None
            )
            # The bare names, as the function reports them next to the paths: a path is
            # not turned into a name here (a name may itself hold the path's separator).
            named = answer.get("groups")
            names = (
                frozenset(name for name in named if isinstance(name, str))
                if isinstance(named, list) else None
            )
        except Exception as exc:  # noqa: BLE001 — any failure means "not learned", never "disabled"
            # the exception text of an AWS error names the function and the error code only
            logger.warning("directory: standing of an account not learned: %s",
                           type(exc).__name__)
            return None
        return Standing(
            exists=exists, enabled=enabled,
            subject=subject if isinstance(subject, str) else None,
            # an account that does not exist is in no group; nothing is read into that
            groups=groups if exists else None,
            username=login if exists and isinstance(login, str) and login else None,
            group_names=names if exists else None,
        )


    # the group the identity stack's initializer creates for the console's administrators
    # (coa/idp/init/idp_init.py CONSOLE_ADMIN_GROUP) and puts the first administrator in
    ADMIN_GROUP = "launchpad-admins"

    # the claim of the ID token that lists a person's groups by full path (the identity
    # stack puts it on the console's client; `groups`, which COA reads, lists bare names)
    ADMIN_GROUP_CLAIM = "group_paths"

    def admin_group(self, settings: Settings) -> AdminGroup | None:
        name = (settings.oidc_admin_group.strip() or self.ADMIN_GROUP).strip("/")
        return AdminGroup(
            name=name,
            claim=settings.oidc_groups_claim.strip() or self.ADMIN_GROUP_CLAIM,
            # a top-level group, by its path: nothing nested under another group counts
            value=f"/{name}",
        )

    # how the identity stack names its two functions an application may invoke
    _DIRECTORY_SUFFIX = "-idp-directory"
    _APPLICATIONS_SUFFIX = "-idp-applications"

    def applications_function(self, settings: Settings) -> str:
        """The identity stack's applications function: the one configured, else the one
        that stands next to the read-only function (same stack, same prefix). Empty when
        neither is known."""
        explicit = settings.oidc_applications_function.strip()
        if explicit:
            return explicit
        directory = settings.oidc_directory_function.strip()
        if not directory.endswith(self._DIRECTORY_SUFFIX):
            return ""
        return directory[: -len(self._DIRECTORY_SUFFIX)] + self._APPLICATIONS_SUFFIX

    def registration_request(self, settings: Settings) -> dict[str, str] | None:
        """What to add to an authorization request so that the provider shows its
        registration page instead of its sign-in page (`prompt=create`, "Initiating User
        Registration via OpenID Connect"), or None when nobody may apply here. The page is
        the provider's own: the password is typed there and never reaches the console."""
        if not self.applications_function(settings):
            return None
        return {"prompt": "create"}

    def applications(self, payload: dict[str, Any], settings: Settings, *,
                     client: Any = None) -> dict[str, Any]:
        """One request to the identity stack's applications function (list-, approve- or
        reject-application), invoked through the AWS API with the host's role. That
        function acts on accounts that may not sign in yet and on nothing else, which is
        why the host may invoke it and not the provider's administration function."""
        function = self.applications_function(settings)
        if not function:
            raise ApplicationsUnavailable("no applications function is configured")
        try:
            response = (client or _lambda_client()).invoke(
                FunctionName=function,
                InvocationType="RequestResponse",
                Payload=json.dumps(payload).encode("utf-8"),
            )
            answer = json.loads(response["Payload"].read())
        except Exception as exc:  # noqa: BLE001 — any failure of the call is "not available"
            logger.warning("applications: the function could not be asked: %s",
                           type(exc).__name__)
            raise ApplicationsUnavailable(type(exc).__name__) from None
        if response.get("FunctionError"):
            # the function's own refusal: a sentence it wrote, about the request it was sent
            message = answer.get("errorMessage") if isinstance(answer, dict) else None
            if isinstance(message, str) and answer.get("errorType") == "ValueError":
                raise ApplicationRefused(message[:500])
            if isinstance(answer, dict) and answer.get("errorType") == _GRANTS_UNAVAILABLE:
                raise DataGrantsUnavailable("the data service's grants could not be asked about")
            raise ApplicationsUnavailable(f"the function reported {response['FunctionError']}")
        if not isinstance(answer, dict):
            raise ApplicationsUnavailable("the answer is not an object")
        return answer


# ── any other standard provider ──────────────────────────────────────────────


class GenericOidcProvider:
    """A standard OpenID Connect provider this product knows nothing else about: sign-in,
    approval in the console, sign-out — and the logout notification where the provider's
    metadata says it sends one."""

    name = "generic"
    # `max_age` is still asked for; a provider that ignores it is not refused for that
    requires_auth_time = False

    def capabilities(self, settings: Settings, metadata: Any) -> Capabilities:
        return Capabilities(
            console_token=False,
            delegated_token=False,
            directory=False,
            logout_notification=bool(metadata.backchannel_logout_supported),
            rp_logout=bool(metadata.end_session_endpoint),
            reauthentication=False,
            token_revocation=bool(metadata.revocation_endpoint),
        )

    def has_directory(self, settings: Settings) -> bool:
        return False

    def sign_in_scopes(self, settings: Settings, metadata: Any) -> str:
        return SCOPES

    def audience_request(self, purpose: str, settings: Settings) -> AudienceRequest | None:
        return None

    def stale_sign_in(self, purpose: str, granted_scopes: frozenset[str],
                      settings: Settings) -> bool:
        return False

    def standing(self, email: str, settings: Settings, *,
                 client: Any = None) -> Standing | None:
        return None

    def token_lapsed(self, description: str | None) -> bool:
        return False  # no wording is known: every refusal is about the person

    def registration_request(self, settings: Settings) -> dict[str, str] | None:
        # registering is that provider's own business, on its own pages
        return None

    def admin_group(self, settings: Settings) -> AdminGroup | None:
        """Only what the deployment names: this product knows nothing about another
        provider's groups. Without `oidc_admin_group` nobody is an administrator by
        group; the built-in administrator approves people and promotes one by hand."""
        name = settings.oidc_admin_group.strip()
        if not name:
            return None
        return AdminGroup(name=name, claim=settings.oidc_groups_claim.strip() or "groups")

    def applications(self, payload: dict[str, Any], settings: Settings, *,
                     client: Any = None) -> dict[str, Any]:
        raise ApplicationsUnavailable("this identity provider has no applications to decide")


_ADAPTERS: dict[str, IdentityProvider] = {
    KeycloakProvider.name: KeycloakProvider(),
    GenericOidcProvider.name: GenericOidcProvider(),
}


def current(settings: Settings | None = None) -> IdentityProvider:
    """The adapter of the configured provider (`Settings.oidc_provider`)."""
    return _ADAPTERS[(settings or get_settings()).oidc_provider]


_ANNOUNCED: set[tuple[str, str]] = set()
_ANNOUNCED_LOCK = threading.Lock()


def announce(settings: Settings, metadata: Any) -> None:
    """Say in the log, once per process and provider, which adapter is in use and what the
    product does without the capabilities this provider lacks."""
    adapter = current(settings)
    key = (adapter.name, settings.oidc_issuer)
    with _ANNOUNCED_LOCK:
        if key in _ANNOUNCED:
            return
        _ANNOUNCED.add(key)
    missing = adapter.capabilities(settings, metadata).missing()
    logger.info("oidc: identity provider adapter %s; not available with this provider: %s",
                adapter.name, ", ".join(sorted(missing)) or "nothing")
    for name, consequence in sorted(missing.items()):
        logger.warning("oidc: without %s — %s", name, consequence)


def reset() -> None:
    """Forget what was announced (tests)."""
    with _ANNOUNCED_LOCK:
        _ANNOUNCED.clear()
