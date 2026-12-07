"""What the entry knows about the identity provider that is deployed with the product (Keycloak).

Only a deployment that brings its own identity provider has any of this: the provider is mounted under ``/idp``
on the entry's address, the entry forwards two prefixes of it and nothing else, and the entry reaches it inside
the VPC. A deployment that signs its users in at somebody else's OpenID Connect provider sets no
``ENTRY_IDP_ORIGIN``; for it the ``/idp/`` paths do not exist, and nothing outside this module names a path,
a realm or a header of Keycloak's. The token rules (``tokens.py``) are OpenID Connect's and take every address
and name from configuration.
"""

from __future__ import annotations

import re

# The identity provider is mounted at /idp. Of everything under it the entry forwards the static resources and
# ONE realm: the environment's. Its name is fixed, not a setting: the same literal as the identity provider's
# initializer and the infrastructure code hold (idp/init/idp_init.py REALM,
# infra/lib/constructs/cn/idp/oidc-settings.ts IDP_REALM); tests/test_idp_contract.py keeps the three equal.
# Every other realm is 404, Keycloak's administration realm (master) included.
IDP_PATH_PREFIX = "/idp"
IDP_REALM = "platform"
# The two literal prefixes forwarded to the identity provider.
IDP_PREFIXES = (f"{IDP_PATH_PREFIX}/realms/{IDP_REALM}/", f"{IDP_PATH_PREFIX}/resources/")

# Methods. Sign-in, tokens, logout, revocation and the provider's pages need GET, POST and OPTIONS, and
# that is all the entry lets through under the two prefixes - with one exception. The provider's own account
# page (<realm>/account/) has three buttons that send DELETE to its API: "sign out" of one device
# (sessions/<id>), "sign out all devices" (sessions) and "end the sessions" of one application
# (applications/<client>/sessions). Refused, they would do nothing and say nothing: somebody who signs an unknown
# device out would still be signed in there. So DELETE is let through to exactly these three, spelled exactly as
# the page spells them: nothing escaped, no trailing slash, no query (the API reads one, "current", which the
# page never sends), not the API's versioned alias.
#
# Read from the image the product builds (idp/keycloak/Dockerfile, Keycloak 26.8): the account API's resource
# classes and the page's own calls. Every other DELETE or PUT of that API stays refused, on purpose - removing
# a credential (the page does that through a sign-in action, which asks for the password again; the bare API
# call would not), unlinking an identity provider, consents, shared resources, verifiable credentials: the
# page of this realm shows no control that sends one. A newer Keycloak whose page sends another call needs
# its path added here; tests/test_forward.py and the real-image gate (idp/scripts/verify_oidc.py, "device")
# say so first.
IDP_METHODS = ("GET", "POST", "OPTIONS")
_ACCOUNT_API = re.escape(f"{IDP_PATH_PREFIX}/realms/{IDP_REALM}/account")
# One path segment as the provider issues a session id and as the deployment names a client: letters, digits,
# "-", "_", "." and "~", not starting with a dot, of a bounded length. Nothing that needs escaping.
_ACCOUNT_ID = r"[A-Za-z0-9_~-][A-Za-z0-9._~-]{0,127}"
_ACCOUNT_DELETES = re.compile(rf"{_ACCOUNT_API}/(?:sessions(?:/{_ACCOUNT_ID})?|applications/{_ACCOUNT_ID}/sessions)")


def idp_methods(target: str) -> tuple[str, ...]:
    """The methods the entry forwards to the identity provider for a target (path and query, as received)."""
    if _ACCOUNT_DELETES.fullmatch(target):
        return (*IDP_METHODS, "DELETE")
    return IDP_METHODS


# Where the provider's own registration form is submitted (an application for an account,
# docs/cn/interfaces/idp.md section 8a), and the form fields the entry reads before it forwards a submission:
# the login name somebody asks for, and the language of the page the form came from. The entry screens
# submissions to this one path (applications.py); every other path under the two prefixes is forwarded unread.
REGISTRATION_PATH = f"{IDP_PATH_PREFIX}/realms/{IDP_REALM}/login-actions/registration"
REGISTRATION_NAME_FIELD = "username"
REGISTRATION_LOCALE_FIELD = "locale"

# Which login names somebody may apply for: the form every account's login name has, minus the names that read
# as an authority or as a part of the system. The initializer holds the same rule and the same list
# (idp/init/registration.py) and applies them again when an application is approved.
LOGIN_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{2,31}")
RESERVED_LOGIN_NAMES = frozenset(
    {
        "admin",
        "administrator",
        "admins",
        "local-admin",
        "localadmin",
        "root",
        "superuser",
        "sysadmin",
        "system",
        "service",
        "support",
        "security",
        "operator",
        "operations",
        "ops",
        "owner",
        "platform",
        "launchpad",
        "coa",
        "keycloak",
        "console",
        "idp",
        "api",
        "enduser-smoke",
        "smoke",
        "test",
        "guest",
        "anonymous",
        "nobody",
        "everyone",
        "null",
        "undefined",
        "postmaster",
        "webmaster",
        "hostmaster",
        "noreply",
        "no-reply",
    }
)
RESERVED_LOGIN_PREFIXES = ("service-account-",)
# A login name that *contains* one of these reads as an authority too ("admin2", "it-support", "launchpad-admin"):
# an administrator who decides applications should never have to tell such a name from the real thing. Wider than
# it needs to be on purpose - somebody whose own name contains one of them is opened an account by an operator,
# whose add-user does not apply this list.
RESERVED_LOGIN_FRAGMENTS = ("admin", "root", "support", "security", "sysop", "helpdesk", "official", "launchpad")


def in_vpc_headers(url: str, idp_origin: str | None, *, public_host: str, public_port: int) -> dict[str, str]:
    """Headers for a request the entry itself makes to the bundled provider's address inside the VPC.

    Keycloak derives its issuer from the forwarding headers, so a token of the public issuer is only recognised
    on a request that says which public origin it stands for. Empty for any other address: a provider that is
    not ours is asked at its own public address and is told nothing about ours.
    """
    if not idp_origin or not url.startswith(idp_origin.rstrip("/") + "/"):
        return {}
    return {"X-Forwarded-Proto": "https", "X-Forwarded-Host": public_host, "X-Forwarded-Port": str(public_port)}
