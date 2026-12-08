# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Lambda entry point for initializing and operating the self-hosted identity provider.

Two callers, one function:

* CloudFormation, directly as a custom resource's service token (no provider
  framework in between, so the only Lambda runtime involved is this function's).
  ``Create`` and ``Update`` run the idempotent initializer; ``Delete`` does nothing
  (the database goes away with the stack). The outcome is sent to the pre-signed
  response URL in every case, including failure.
* An operator, by direct invocation with ``{"action": ...}``:

  ``initialize``   run the initializer again; ``{"resetAdminPassword": true}``
                   sets the first admin's password back to the Secrets Manager value
  ``add-user``     ``{"email": ..., "groups": [...], "resetPassword": false}`` —
                   creates the user with a generated temporary password, stores
                   that password in Secrets Manager and returns the secret's name

                   Neither of the two enables an account that was disabled, whatever else
                   it does for it (a new password, a group, an address): the answer says
                   so (``"enabled": false``, ``"adminEnabled": false``) and ``enable-user``
                   is the one action that lets a disabled account sign in again. Where it
                   changes who holds an address - a new account, another address for an
                   existing one - the data service's grants to that address are taken back
                   first (``grants.py``): an address is handed on without any
  ``delete-user``  ``{"email": ...}`` — what the data service granted the account is taken back
                   first (``grants.py``; ``grantsRevoked`` in the answer), and nothing is deleted
                   while the person is the only owner of a data domain. Named for an account that
                   does not exist, it takes back what is still granted to that address
  ``disable-user`` ``{"email": ...}`` — the account can no longer sign in or refresh, and its
                   sessions in every application of the realm are ended
  ``enable-user``  ``{"email": ...}``
  ``get-user``     ``{"email": ...}`` — whether the account exists, is enabled, has a verified
                   e-mail, and its groups
  ``remove-from-group``  ``{"username": ..., "group": ...}`` (or ``"email"``) — takes the account
                   out of one group (add-user puts it in). For the console's administrators'
                   group, ``launchpad-admins``: the console demotes the person at their next
                   sign-in and, with the read-only function, within its next check

  Service identities (unattended callers of a service MCP runtime), each ``{"name": ...}``:

  ``add-service-identity``      creates the confidential client (client credentials only), disabled,
                                stores its credentials in Secrets Manager and returns the
                                secret's name and the principal (the ``sub`` to grant a role to
                                and to configure on the service runtime). Run again: settings
                                re-applied, secret unchanged
  ``rotate-service-identity``   new client secret, stored under the same name
  ``enable-service-identity``   the last step of going live: refused unless the resource policy
                                was verified for the runtime that is deployed now; then enables
                                the client and marks the control item enabled. A service runtime
                                refuses every tool call until this has run
  ``disable-service-identity``  marks the control item disabled (effective at the next tool
                                call), then disables the client
  ``delete-service-identity``   leaves it disabled, deletes the client and the secret
  ``set-service-identity-limits``  ``{"callsPerMinute": n, "callsPerDay": n}`` (null = default):
                                effective at the next tool call, no deployment
  ``set-service-identity-namespaces``  ``{"namespaces": [...], "expected": [...], "by": ...}`` — which
                                namespaces the service runtime serves (its pin): effective at
                                the next tool call, no deployment. ``expected`` is the pin the
                                caller read (``[]`` for none); the write is refused when the
                                pin is something else by then. ``[]`` as ``namespaces`` takes
                                the pin away: the runtime then refuses every tool call. It
                                opens nothing by itself: the namespace's owner still has to
                                grant ``mcp-service-reader`` to the principal. ``by`` is who
                                asks, as they state it; it is logged with the pin before and
                                after and kept in the control item

  Applications for an account (somebody registered on the realm's own page and waits for an
  administrator; ``applications.py``). The first six are also everything the applications
  function does (``applications_handler``), which is the one the Launchpad console may invoke:

  ``list-applications``     ``{"first": 0, "max": 50, "search": ...}`` — one page of the accounts that
                            wait, by login name (``max`` at most 100, ``search`` a part of a login
                            name), how many wait in all (``total``), the accounts apart, and
                            whether the form is open. ``{"id": ...}`` instead: that application
                            alone, or none
  ``approve-application``   ``{"id": ..., "username": ..., "groups": [...], "by": ...}`` — the account
                            may sign in from now on; ``groups`` only from the deployment's list. What
                            the data service still has granted to the address the account gets - left
                            by an earlier account of the login name - is taken back first
                            (``grantsRevoked``)
  ``reject-application``    ``{"id": ..., "username": ..., "by": ...}`` — the account is deleted
  ``reject-applications``   ``{"applications": [{"id": ..., "username": ...}, ...], "by": ...}`` — up to
                            100 at once, each checked as one rejection checks it; the answer names
                            those ``rejected``, those gone already (``notFound``) and those left
                            with why (``refused``)
  ``check-applications``    opens or closes the form by the rule - closed when the realm no longer
                            holds an unapproved account back - and counts the accounts that are
                            neither. It changes no account and deletes none, however long an
                            application has waited (what the schedule runs)
  ``delete-approved-account``  ``{"id": ..., "username": ..., "by": ...}`` — the reverse of an approval:
                            deletes an account that came in through the page and was approved, as the
                            approval left it. Never an account an operator opened or has changed since
                            (another group, an address of its own), never the first administrator.
                            The data service's grants to the account go first (``grantsRevoked``);
                            while the person is the only owner of a data domain nothing is deleted
                            and the answer names the domains (``soleOwnerOf``)
  ``set-applications``      ``{"open": false}`` — an operator closes the form until ``{"open": true}``.
                            The administration function only

  ``list-ownerless-grants``  the data service's grants to people who have no account in the realm
                            (an account deleted in the provider's own console).
                            Reads only. The administration function only

  Login clients (applications that sign their users in through the realm with their own
  back end; the Launchpad console's is declared by the deployment and needs no action):

  ``ensure-login-client``   ``{"clientId": ..., "redirectUris": [...], "postLogoutRedirectUris": [...],
                            "backchannelLogoutUri": ...,
                            "audience": ..., "accessTokenLifespanSeconds": 900, "groups": false}`` —
                            creates the confidential client (Authorization Code + PKCE) or brings an
                            existing one to exactly these settings, stores its credentials in
                            Secrets Manager and returns the secret's name. The secret is unchanged
                            when the client exists
  ``rotate-login-client``   ``{"clientId": ...}``: new client secret, stored under the same name
  ``delete-login-client``   ``{"clientId": ...}``: deletes the client and the secret

Passwords and client secrets are read from and written to Secrets Manager inside this
function. They are never part of an event, a response, or a log line.

Environment:
  IDP_INTERNAL_URL          Keycloak inside the VPC, including /idp
  IDP_ENTRY_ORIGIN          https://<ENTRY_IP>:8443
  IDP_BOOTSTRAP_CLIENT_ID   bootstrap admin service account (master realm)
  IDP_BOOTSTRAP_SECRET_ARN  its secret
  IDP_ADMIN_USERNAME        first administrator's login name (``admin``)
  IDP_ADMIN_EMAIL           first administrator's e-mail. One of the two is required: a login
                            name alone gets the address ``<login name>@<realm>.invalid``; an
                            e-mail alone is the login name too
  IDP_ADMIN_PASSWORD_SECRET_ARN  first administrator's password
  IDP_USER_SECRET_PREFIX    name prefix for passwords generated by add-user
  IDP_SERVICE_SECRET_PREFIX name prefix for service identities' credentials
  IDP_SERVICE_RATE_TABLE    table holding the service runtimes' counters and control items
  IDP_SERVICE_RUNTIME_PARAMETER_PREFIX  SSM prefix under which the stack records each deployed
                            service runtime (``<prefix><name>/runtime-arn``)
  IDP_LOGIN_SECRET_PREFIX   name prefix for login clients' credentials
  IDP_LAUNCHPAD_ORIGIN      public origin of the Launchpad console; when set, its login client
                            (IDP_LAUNCHPAD_CLIENT_ID, default ``launchpad-web``) is part of what
                            ``initialize`` creates and re-applies
  IDP_GRANTS_FUNCTION       the data service's account-grants function, asked to take an account's grants
                            back before the account is deleted or an address changes hands
                            (``grants.py``). Unset: nothing is asked
  IDP_APPLICATION_GROUPS    groups an approval may add the account to, comma separated
                            (``launchpad-users``); never the administrators' group
  IDP_CLIENT_ID, IDP_ADMIN_GROUP, IDP_EXTRA_REDIRECT_URIS  optional

The realm is not a setting: it is ``idp_init.REALM``.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import time
import urllib.request
from typing import Any

import applications
import boto3
import grants
import idp_init

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# Time left for Keycloak to come up, inside the function's own timeout.
_READY_TIMEOUT_S = 540.0

_secrets_client: Any = None


def _secrets() -> Any:
    global _secrets_client  # noqa: PLW0603
    if _secrets_client is None:
        _secrets_client = boto3.client("secretsmanager")
    return _secrets_client


def _read_secret(secret_id: str) -> str:
    return str(_secrets().get_secret_value(SecretId=secret_id)["SecretString"])


def _config() -> idp_init.IdpConfig:
    env = dict(os.environ)
    return idp_init.config_from_env(
        {
            "IDP_BASE_URL": env["IDP_INTERNAL_URL"],
            "IDP_ENTRY_ORIGIN": env["IDP_ENTRY_ORIGIN"],
            "IDP_BOOTSTRAP_CLIENT_ID": env["IDP_BOOTSTRAP_CLIENT_ID"],
            "IDP_BOOTSTRAP_CLIENT_SECRET": _read_secret(env["IDP_BOOTSTRAP_SECRET_ARN"]),
            **{
                k: env[k]
                for k in (
                    "IDP_CLIENT_ID",
                    "IDP_ADMIN_GROUP",
                    "IDP_EXTRA_REDIRECT_URIS",
                    "IDP_LAUNCHPAD_CLIENT_ID",
                    "IDP_LAUNCHPAD_ORIGIN",
                )
                if k in env
            },
        }
    )


def _initialize(*, reset_admin_password: bool = False, previous_admin: str | None = None) -> dict[str, Any]:
    config = _config()
    if config.login_clients:
        # Found before anything is changed, not after the clients exist without their credentials.
        _login_secret_prefix()
    idp_init.wait_until_ready(config, timeout_s=_READY_TIMEOUT_S)
    admin = idp_init.KeycloakAdmin(config)
    summary = idp_init.initialize(
        config,
        admin_username=os.environ.get("IDP_ADMIN_USERNAME"),
        admin_email=os.environ.get("IDP_ADMIN_EMAIL"),
        admin_password=_read_secret(os.environ["IDP_ADMIN_PASSWORD_SECRET_ARN"]),
        reset_admin_password=reset_admin_password,
        previous_admin=previous_admin,
        admin=admin,
    )
    # The declared login clients' credentials, where their applications read them. Written on
    # every run: the document also carries the settings, which a deployment may have changed.
    summary["loginClientSecretNames"] = [
        _store_login_credentials(config, spec, _login_client_secret(admin, config, spec.client_id))
        for spec in config.login_clients
    ]
    return summary


def user_secret_name(username: str) -> str:
    """Secrets Manager name that holds the temporary password generated for the account *username*."""
    return f"{os.environ['IDP_USER_SECRET_PREFIX']}{idp_init.normalize_account_name(username)}"


def _store_password(name: str, password: str, username: str) -> None:
    client = _secrets()
    try:
        client.create_secret(
            Name=name,
            SecretString=password,
            Description=f"Temporary sign-in password for {username}; must be changed at first sign-in.",
        )
    except client.exceptions.ResourceExistsException:
        client.put_secret_value(SecretId=name, SecretString=password)


USER_ACTION_KEYS = {
    "add-user": frozenset({"action", "username", "email", "groups", "resetPassword"}),
    "delete-user": frozenset({"action", "username", "email"}),
    "disable-user": frozenset({"action", "username", "email"}),
    "enable-user": frozenset({"action", "username", "email"}),
    "get-user": frozenset({"action", "username", "email"}),
    "remove-from-group": frozenset({"action", "username", "email", "group"}),
}


def user_request(event: dict[str, Any]) -> dict[str, Any]:
    """Check a user action's event and return what it asks for, normalized. No call is made.

    ``add-user``: ``{"username", "email" (or None), "groups", "resetPassword"}``. The login
    name is required and is not an e-mail address; the address is optional.
    The other actions: ``{"username": …}`` or ``{"email": …}``, whichever the event named
    the account by - exactly one of the two.

    Raises:
        ValueError: The action is not a user action, a key is unknown, or a value is malformed.
    """
    action = event.get("action")
    allowed = USER_ACTION_KEYS.get(str(action))
    if allowed is None:
        raise ValueError(f"not a user action: {action!r}")
    unknown = sorted(set(event) - allowed)
    if unknown:
        takes = ", ".join(sorted(allowed - {"action"}))
        raise ValueError(f"{action} does not take {', '.join(unknown)}; it takes {takes}")
    username, email = event.get("username"), event.get("email")
    group = event.get("group")
    if action == "remove-from-group" and (not isinstance(group, str) or not group or any(c in group for c in " ,/")):
        raise ValueError('remove-from-group: name the group ("group")')
    if action != "add-user":
        if (username is None) == (email is None):
            raise ValueError(
                f'{action}: name the account by its login name ("username") or by its address ("email"), one of the two'
            )
        if username is not None:
            if not isinstance(username, str):
                raise ValueError(f"{action}: the login name must be a string")
            return {"username": idp_init.normalize_username(username)}
        if not isinstance(email, str):
            raise ValueError(f"{action}: the e-mail address must be a string")
        return {"email": idp_init.normalize_email(email)}

    login = idp_init.normalize_account_name(username)
    address = None
    if email is not None:
        if not isinstance(email, str):
            raise ValueError("add-user: the e-mail address must be a string")
        address = idp_init.normalize_email(email)
        if idp_init.is_placeholder_email(address):
            # The made-up addresses are derived from login names: one given by hand could be another account's.
            raise ValueError(f'add-user: {address} is not a mailbox; leave "email" out for an account without one')
    groups = event.get("groups") or ()
    if isinstance(groups, str) or not all(isinstance(group, str) and group for group in groups):
        raise ValueError("add-user: groups must be a list of group names")
    reset = event.get("resetPassword", False)
    if not isinstance(reset, bool):
        raise ValueError("add-user: resetPassword must be true or false")
    return {"username": login, "email": address, "groups": tuple(groups), "resetPassword": reset}


def _add_user(event: dict[str, Any]) -> dict[str, Any]:
    asked = user_request(event)
    config = _config()
    admin = idp_init.KeycloakAdmin(config)
    username, groups, reset = asked["username"], asked["groups"], asked["resetPassword"]
    existing = idp_init.find_user_by_username(admin, config, username)
    # Without an address: the one the account already has, or - for a new account - the made-up one of an
    # account without a mailbox (as for the first administrator). Asking again without the address must not
    # take away the address somebody gave it earlier.
    email = asked["email"] or str((existing or {}).get("email") or "") or idp_init.placeholder_email(username)
    if asked["email"]:
        holder = idp_init.find_user(admin, config, asked["email"])
        if holder is not None and (existing is None or holder["id"] != existing["id"]):
            # Refused here, before a password is stored: a refusal must not leave a secret behind for an
            # account that was never opened. (ensure_user refuses the same thing, for every other caller.)
            raise ValueError(f"the e-mail of {username!r} already belongs to another account")
    taken = _grants_before_an_address_changes_hands(admin, config, existing, email)
    password = idp_init.generate_password() if (existing is None or reset) else None
    secret_name = user_secret_name(username) if password else None
    if password and secret_name:
        # Stored first: if the next call fails the secret is merely unused, whereas a
        # user whose password was never recorded could not sign in at all.
        _store_password(secret_name, password, username)
    _user_id, created = idp_init.ensure_user(
        admin,
        config,
        email=email,
        username=username,
        password=password,
        groups=groups,
        temporary=True,
        reset_password=reset,
    )
    return {
        "username": username,
        "email": email,
        "created": created,
        # False: the account is disabled, as it was before this. Nothing add-user does - a new
        # password, a group, an address - enables an account; enable-user does.
        "enabled": bool((idp_init.find_user_by_username(admin, config, username) or {}).get("enabled", False)),
        "groups": list(groups),
        "passwordSecretName": secret_name,
        **taken,
    }


def _grants_before_an_address_changes_hands(
    admin: idp_init.KeycloakAdmin, config: idp_init.IdpConfig, existing: dict[str, Any] | None, email: str
) -> dict[str, Any]:
    """Take back the data service's grants to an address before add-user changes who holds it (``grants.py``).

    The data service grants by address. An account that is given another address leaves its
    old one, where the grants would wait for whoever gets it next; and the address an account
    is about to get - a new account's, or an existing account's new one - is held by nobody
    now, so whatever is granted to it was left behind. Both go before anything else changes;
    an account that keeps its address is not asked about. Returns what the answer carries.

    Raises:
        ValueError: The account is the only owner of a data domain under the address it would leave.
        grants.GrantsUnavailable: The grants were not all taken back. Nothing was changed.
    """
    before = str((existing or {}).get("email") or "")
    if existing is not None and before == email:
        return {}
    revoked, asked = 0, False
    if before:
        left = grants.take_back(admin, config, [before])
        if left.sole_owner_of:
            raise ValueError(grants.sole_owner_refusal("add-user: the account's address is not changed", left))
        revoked, asked = revoked + left.revoked, asked or left.asked
    if idp_init.find_user(admin, config, email) is None:
        found = grants.take_back_ownerless([email])
        revoked, asked = revoked + found.revoked, asked or found.asked
    return {"grantsRevoked": revoked} if asked else {}


def _named(asked: dict[str, Any], account: dict[str, Any] | None) -> dict[str, Any]:
    """How an answer names the account: by both names when it exists, else by the one the event gave."""
    if account is None:
        return dict(asked)
    return {"username": str(account.get("username") or ""), "email": str(account.get("email") or "")}


def _delete_user(event: dict[str, Any]) -> dict[str, Any]:
    asked = user_request(event)
    config = _config()
    admin = idp_init.KeycloakAdmin(config)
    account = idp_init.find_account(admin, config, **asked)
    # The data service's grants go first (``grants.py``): the account's, or - when there is no
    # such account - what was left under the name asked for, as long as nobody holds it.
    if account is not None:
        taken = grants.take_back(admin, config, [str(account.get("email") or ""), str(account["id"])])
        if taken.sole_owner_of:
            raise ValueError(grants.sole_owner_refusal("delete-user: the account is not deleted", taken))
    else:
        name = asked.get("email") or asked["username"]
        address = name if "@" in name else idp_init.placeholder_email(name)
        nobody = idp_init.find_user(admin, config, address) is None
        taken = grants.take_back_ownerless([address]) if nobody else grants.TakenBack()
    deleted = idp_init.delete_user(admin, config, **asked)
    # The secret only ever holds the temporary password of the user that was just removed. It is named by
    # the login name: the account's own, or the one asked for when there was no such account any more.
    login = str((account or {}).get("username") or asked.get("username") or "")
    client = _secrets()
    try:
        secret_name = user_secret_name(login) if login else None
    except ValueError:
        secret_name = None  # not a name add-user could have opened an account under
    if secret_name:
        with contextlib.suppress(client.exceptions.ResourceNotFoundException):
            client.delete_secret(SecretId=secret_name, ForceDeleteWithoutRecovery=True)
    return {**_named(asked, account), "deleted": deleted, **taken.answer()}


def _list_ownerless_grants(event: dict[str, Any]) -> dict[str, Any]:
    """The data service's grants to people who have no account in the realm. Reads only.

    A grant names a person by address. One whose account is gone - removed in the provider's
    own console - is held by whoever gets the address next, until
    the address is given out through this function or the applications function, which take
    such grants back first. This lists them so that somebody can decide before that:
    ``delete-user`` with the address takes them back, and so does revoking them on the data
    service's own pages. A grant made ahead of time for somebody who has no account yet is
    listed as well: nothing here can tell the two apart.
    """
    unknown = sorted(set(event) - {"action"})
    if unknown:
        raise ValueError(f"list-ownerless-grants does not take {', '.join(unknown)}")
    listed = grants.every_persons_grants()
    if listed is None:
        return {"asked": False, "ownerless": [], "held": 0, "truncated": False}
    config = _config()
    admin = idp_init.KeycloakAdmin(config)
    ownerless: list[dict[str, Any]] = []
    held = 0
    for entry in listed["principals"]:
        principal = str(entry.get("principalId") or "")
        if grants.holds_account(admin, config, principal):
            held += 1
        else:
            ownerless.append({"principal": principal, "grants": entry.get("grants") or []})
    return {"asked": True, "ownerless": ownerless, "held": held, "truncated": bool(listed.get("truncated"))}


def _switch_user(event: dict[str, Any], *, enabled: bool) -> dict[str, Any]:
    asked = user_request(event)
    config = _config()
    admin = idp_init.KeycloakAdmin(config)
    account = idp_init.find_account(admin, config, **asked)
    found = idp_init.set_user_enabled(admin, config, asked.get("email"), enabled, username=asked.get("username"))
    return {**_named(asked, account), "found": found, "enabled": enabled if found else None}


def _remove_from_group(event: dict[str, Any]) -> dict[str, Any]:
    """Take one account out of one group. Says whether it was found, and the groups it is in afterwards."""
    asked = user_request(event)  # the account, by one of its two names; the group was checked with it
    group = str(event["group"])
    config = _config()
    admin = idp_init.KeycloakAdmin(config)
    account = idp_init.find_account(admin, config, **asked)
    if account is None:
        return {**asked, "group": group, "found": False, "removed": False}
    before = idp_init.describe_user(admin, config, username=str(account["username"])) or {}
    removed = group in before.get("groups", []) and idp_init.remove_user_from_group(
        admin, config, str(account["username"]), group
    )
    after = idp_init.describe_user(admin, config, username=str(account["username"])) or {}
    return {
        **_named(asked, account),
        "group": group,
        "found": True,
        "removed": removed,
        "groups": after.get("groups", []),
    }


def _get_user(event: dict[str, Any]) -> dict[str, Any]:
    asked = user_request(event)
    config = _config()
    user = idp_init.describe_user(idp_init.KeycloakAdmin(config), config, **asked)
    return {**asked, "exists": user is not None, **(user or {})}


# ── service identities ───────────────────────────────────────────────────────

_dynamodb_client: Any = None
_ssm_client: Any = None


def _dynamodb() -> Any:
    global _dynamodb_client  # noqa: PLW0603
    if _dynamodb_client is None:
        _dynamodb_client = boto3.client("dynamodb")
    return _dynamodb_client


def service_secret_name(name: str) -> str:
    """Secrets Manager name that holds the credentials of the service identity *name*."""
    idp_init.service_client_id(name)  # validates the name
    return f"{os.environ['IDP_SERVICE_SECRET_PREFIX']}{name}"


def _service_name(event: dict[str, Any]) -> str:
    name = str(event.get("name") or "")
    idp_init.service_client_id(name)
    return name


def _store_service_credentials(config: idp_init.IdpConfig, name: str, client_secret: str) -> str:
    secret_name = service_secret_name(name)
    document = json.dumps(
        {
            "clientId": idp_init.service_client_id(name),
            "clientSecret": client_secret,
            "tokenEndpoint": idp_init.service_token_endpoint(config),
            "audience": idp_init.SERVICE_AUDIENCE,
        }
    )
    client = _secrets()
    try:
        client.create_secret(
            Name=secret_name,
            SecretString=document,
            Description=f"Client credentials of the COA MCP service identity {name}.",
        )
    except client.exceptions.ResourceExistsException:
        client.put_secret_value(SecretId=secret_name, SecretString=document)
    return secret_name


_CONTROL_KEY = "CONTROL"
_LIMIT_ATTRIBUTES = {"callsPerMinute": 6000, "callsPerDay": 1_000_000}


def _control_key(principal: str) -> dict[str, Any]:
    return {"pk": {"S": f"SERVICE#{principal}"}, "sk": {"S": _CONTROL_KEY}}


def _rate_table() -> str:
    return os.environ.get("IDP_SERVICE_RATE_TABLE", "").strip()


def _set_enabled(principal: str, enabled: bool) -> str:
    """Write ``enabled`` on the principal's control item, keeping its other attributes.

    The service runtime serves only while the item says ``enabled`` true; no item means
    disabled. Returns what was done, for the response.
    """
    table = _rate_table()
    if not table:
        return "not-configured"
    client = _dynamodb()
    try:
        client.update_item(
            TableName=table,
            Key=_control_key(principal),
            UpdateExpression="SET #enabled = :enabled",
            ExpressionAttributeNames={"#enabled": "enabled"},
            ExpressionAttributeValues={":enabled": {"BOOL": enabled}},
        )
    except client.exceptions.ResourceNotFoundException:
        # The table comes with the first service runtime; without it there is no runtime to stop.
        return "no-table"
    return "enabled" if enabled else "disabled"


def _ssm() -> Any:
    global _ssm_client  # noqa: PLW0603
    if _ssm_client is None:
        _ssm_client = boto3.client("ssm")
    return _ssm_client


def _require_verified_policy(name: str, principal: str) -> None:
    """Refuse to enable unless the resource policy was verified for the runtime that is deployed now.

    ``scripts/cn_service_runtime_policy.py verify`` records the runtime it verified in the
    control item. The stack records the deployed runtime in an SSM parameter. They must be
    the same runtime: one that was replaced since has no policy at all.
    """
    table = _rate_table()
    prefix = os.environ.get("IDP_SERVICE_RUNTIME_PARAMETER_PREFIX", "").strip()
    if not table or not prefix:
        raise ValueError("enabling needs IDP_SERVICE_RATE_TABLE and IDP_SERVICE_RUNTIME_PARAMETER_PREFIX")
    ssm = _ssm()
    try:
        deployed = str(ssm.get_parameter(Name=f"{prefix}{name}/runtime-arn")["Parameter"]["Value"])
    except ssm.exceptions.ParameterNotFound:
        raise ValueError(f"no service runtime is deployed for {name!r}; deploy it before enabling") from None
    client = _dynamodb()
    try:
        item = client.get_item(TableName=table, Key=_control_key(principal), ConsistentRead=True).get("Item") or {}
    except client.exceptions.ResourceNotFoundException:
        raise ValueError(f"no service runtime is deployed for {name!r}; deploy it before enabling") from None
    try:
        caller = str(ssm.get_parameter(Name=f"{prefix}{name}/caller-role-arn")["Parameter"]["Value"])
    except ssm.exceptions.ParameterNotFound:
        raise ValueError(f"no service runtime is deployed for {name!r}; deploy it before enabling") from None
    verified = (item.get("verifiedRuntimeArn") or {}).get("S")
    verified_caller = (item.get("verifiedCallerRoleArn") or {}).get("S")
    if not deployed or verified != deployed or not caller or verified_caller != caller:
        raise ValueError(
            "the resource policy has not been verified for the deployed runtime and the configured caller role; "
            "run scripts/cn_service_runtime_policy.py put and verify, then enable"
        )


def _add_service_identity(event: dict[str, Any]) -> dict[str, Any]:
    name = _service_name(event)
    config = _config()
    admin = idp_init.KeycloakAdmin(config)
    internal_id, created = idp_init.ensure_service_client(admin, config, name)
    principal = idp_init.service_account_subject(admin, config, internal_id)
    secret_name = _store_service_credentials(
        config, name, idp_init.read_service_client_secret(admin, config, internal_id)
    )
    return {
        "name": name,
        "created": created,
        "clientId": idp_init.service_client_id(name),
        "principal": principal,
        "audience": idp_init.SERVICE_AUDIENCE,
        "credentialsSecretName": secret_name,
    }


def _existing_service_client(admin: idp_init.KeycloakAdmin, config: idp_init.IdpConfig, name: str) -> str:
    current = idp_init.find_service_client(admin, config, name)
    if current is None:
        raise ValueError(f"no service identity named {name!r}")
    return str(current["id"])


def _rotate_service_identity(event: dict[str, Any]) -> dict[str, Any]:
    name = _service_name(event)
    config = _config()
    admin = idp_init.KeycloakAdmin(config)
    internal_id = _existing_service_client(admin, config, name)
    secret_name = _store_service_credentials(
        config, name, idp_init.rotate_service_client_secret(admin, config, internal_id)
    )
    return {"name": name, "rotated": True, "credentialsSecretName": secret_name}


def _switch_service_identity(event: dict[str, Any], *, enabled: bool) -> dict[str, Any]:
    name = _service_name(event)
    config = _config()
    admin = idp_init.KeycloakAdmin(config)
    internal_id = _existing_service_client(admin, config, name)
    principal = idp_init.service_account_subject(admin, config, internal_id)
    if enabled:
        # Nothing is switched on for a runtime whose resource policy was not verified.
        _require_verified_policy(name, principal)
        # The client first: the runtime must not be let through to a client that cannot get a token.
        idp_init.set_service_client_enabled(admin, config, name, True)
        control = _set_enabled(principal, True)
    else:
        # The control item first: it stops the runtime at the next tool call, whatever happens afterwards.
        control = _set_enabled(principal, False)
        idp_init.set_service_client_enabled(admin, config, name, False)
    return {"name": name, "principal": principal, "enabled": enabled, "control": control}


def _set_service_identity_limits(event: dict[str, Any]) -> dict[str, Any]:
    """Set or clear the call limits in the control item; the runtime reads them at every tool call."""
    name = _service_name(event)
    given = {key: event[key] for key in _LIMIT_ATTRIBUTES if key in event}
    if not given:
        raise ValueError("give callsPerMinute and/or callsPerDay (a positive integer, or null for the default)")
    for key, value in given.items():
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= _LIMIT_ATTRIBUTES[key]
        ):
            raise ValueError(f"{key} must be an integer from 1 to {_LIMIT_ATTRIBUTES[key]}, or null")
    table = _rate_table()
    if not table:
        raise ValueError("IDP_SERVICE_RATE_TABLE is not configured")
    config = _config()
    admin = idp_init.KeycloakAdmin(config)
    principal = idp_init.service_account_subject(admin, config, _existing_service_client(admin, config, name))
    sets = [key for key, value in given.items() if value is not None]
    removes = [key for key, value in given.items() if value is None]
    expression = " ".join(
        part
        for part in (
            "SET " + ", ".join(f"#{key} = :{key}" for key in sets) if sets else "",
            "REMOVE " + ", ".join(f"#{key}" for key in removes) if removes else "",
        )
        if part
    )
    arguments: dict[str, Any] = {
        "TableName": table,
        "Key": _control_key(principal),
        "UpdateExpression": expression,
        "ExpressionAttributeNames": {f"#{key}": key for key in given},
    }
    if sets:
        arguments["ExpressionAttributeValues"] = {f":{key}": {"N": str(given[key])} for key in sets}
    _dynamodb().update_item(**arguments)
    return {"name": name, "principal": principal, "limits": given}


# The pin of a service runtime: the namespaces it serves (packages/mcp-server, service_mode.CallGate).
_NAMESPACE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_MAX_NAMESPACES = 10
_NAMESPACES_KEYS = frozenset({"action", "name", "namespaces", "expected", "by"})
_BY = re.compile(r"[\x20-\x7e]{1,256}")
# The mark of the other writer of the open set: the agent-access function behind the console
# writes ``namespacesSetBy = "console:<sub>"`` and reads that mark to decide whether its
# records of who opened which namespace still stand. An invoker who states a name that
# begins like it would make stale records stand again, so the name is not accepted here.
_RESERVED_BY_PREFIX = "console:"


def _namespace_list(event: dict[str, Any], key: str) -> list[str]:
    """``event[key]`` as a sorted list of distinct namespace ids, or a refusal. An empty list is "none"."""
    value = event.get(key)
    if (
        not isinstance(value, list)
        or len(value) > _MAX_NAMESPACES
        or any(not isinstance(entry, str) or not _NAMESPACE_ID.fullmatch(entry) for entry in value)
        or len(set(value)) != len(value)
    ):
        raise ValueError(
            f"{key} must be a list of at most {_MAX_NAMESPACES} distinct namespace ids "
            "(letters, digits, '-' and '_', at most 64 characters); [] means none"
        )
    return sorted(value)


def _pin_of(item: dict[str, Any]) -> list[str] | None:
    """The pin in a control item as a sorted list; ``[]`` when there is none; ``None`` when it is not a string set."""
    raw = item.get("namespaces")
    if raw is None:
        return []
    values = raw.get("SS") if isinstance(raw, dict) and set(raw) == {"SS"} else None
    return sorted(values) if isinstance(values, list) and all(isinstance(value, str) for value in values) else None


def _clipped(value: Any, limit: int = 300) -> str:
    """``value`` as it was sent, for a log line: one line of text, cut."""
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return "".join(character if character.isprintable() else "?" for character in text)[:limit]


def _set_service_identity_namespaces(event: dict[str, Any]) -> dict[str, Any]:
    """The pin of a service runtime; a change that is refused leaves a line too.

    A refusal - a pin that is no longer what ``expected`` says, an id of another shape, a
    missing ``by`` - is somebody trying to change which namespaces the endpoint serves. The
    line says who (as stated), what they asked to write and why it was refused; the values
    are logged as sent, cut to a length, because a refused request may hold anything.
    """
    try:
        return _write_service_identity_namespaces(event)
    except ValueError as refusal:
        logger.warning(
            json.dumps(
                {
                    "event": "idp_set-service-identity-namespaces_refused",
                    "name": _clipped(event.get("name"), 64),
                    "by": _clipped(event.get("by")),
                    "namespaces": _clipped(event.get("namespaces"), 800),
                    "expected": _clipped(event.get("expected"), 800),
                    "reason": _clipped(str(refusal)),
                }
            )
        )
        raise


def _write_service_identity_namespaces(event: dict[str, Any]) -> dict[str, Any]:
    """Set, change or take away the pin in the control item; the runtime reads it at every tool call.

    One conditional write: the pin must still be what the caller read (``expected``), so two
    operators who change it at the same time cannot overwrite one another unseen, and a pin
    is never replaced by somebody who has not looked at it. Only the pin and the two
    attributes that say who set it and when are written; the switch, the verification and
    the limits are untouched, and nothing is enabled.
    """
    unknown = sorted(set(event) - _NAMESPACES_KEYS)
    if unknown:
        raise ValueError(f"set-service-identity-namespaces takes name, namespaces, expected and by; not {unknown[0]!r}")
    name = _service_name(event)
    for key in ("namespaces", "expected"):
        if key not in event:
            raise ValueError(f"give {key}: a list of namespace ids ([] means none)")
    namespaces = _namespace_list(event, "namespaces")
    expected = _namespace_list(event, "expected")
    by = event.get("by")
    if not isinstance(by, str) or not _BY.fullmatch(by) or not by.strip():
        raise ValueError("give by: who asks for this change (1 to 256 printable ASCII characters)")
    if by.strip().lower().startswith(_RESERVED_BY_PREFIX):
        raise ValueError(
            f"by may not begin with {_RESERVED_BY_PREFIX!r}: that marks a change made in the console, "
            "by the agent-access function; state who you are"
        )
    table = _rate_table()
    if not table:
        raise ValueError("IDP_SERVICE_RATE_TABLE is not configured")
    config = _config()
    admin = idp_init.KeycloakAdmin(config)
    principal = idp_init.service_account_subject(admin, config, _existing_service_client(admin, config, name))
    at = int(time.time())
    names = {"#namespaces": "namespaces", "#at": "namespacesSetAt", "#by": "namespacesSetBy"}
    values: dict[str, Any] = {":at": {"N": str(at)}, ":by": {"S": by}}
    expression = "SET #at = :at, #by = :by"
    if namespaces:
        expression = "SET #namespaces = :namespaces, #at = :at, #by = :by"
        values[":namespaces"] = {"SS": namespaces}
    else:
        expression += " REMOVE #namespaces"
    if expected:
        condition = "#namespaces = :expected"
        values[":expected"] = {"SS": expected}
    else:
        condition = "attribute_not_exists(#namespaces)"
    client = _dynamodb()
    try:
        client.update_item(
            TableName=table,
            Key=_control_key(principal),
            UpdateExpression=expression,
            ConditionExpression=condition,
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )
    except client.exceptions.ResourceNotFoundException:
        raise ValueError(
            f"no service runtime is deployed for {name!r}; deploy it before setting its namespaces"
        ) from None
    except client.exceptions.ConditionalCheckFailedException:
        item = client.get_item(TableName=table, Key=_control_key(principal), ConsistentRead=True).get("Item") or {}
        current = _pin_of(item)
        found = "something that is not a set of namespace ids" if current is None else json.dumps(current)
        raise ValueError(
            f"the namespaces of {name!r} are not what expected says: they are {found}. "
            "Nothing was changed; read them again and repeat with that as expected"
        ) from None
    return {
        "name": name,
        "principal": principal,
        "namespaces": namespaces,
        "previous": expected,
        "by": by,
        "at": at,
    }


def _delete_service_identity(event: dict[str, Any]) -> dict[str, Any]:
    name = _service_name(event)
    config = _config()
    admin = idp_init.KeycloakAdmin(config)
    current = idp_init.find_service_client(admin, config, name)
    control = "not-found"
    principal = None
    if current is not None:
        principal = idp_init.service_account_subject(admin, config, str(current["id"]))
        # Left disabled: a service runtime that is still deployed for this principal keeps refusing.
        control = _set_enabled(principal, False)
    deleted = idp_init.delete_service_client(admin, config, name)
    client = _secrets()
    with contextlib.suppress(client.exceptions.ResourceNotFoundException):
        client.delete_secret(SecretId=service_secret_name(name), ForceDeleteWithoutRecovery=True)
    return {"name": name, "principal": principal, "deleted": deleted, "control": control}


# ── login clients ────────────────────────────────────────────────────────────


def _login_secret_prefix() -> str:
    prefix = os.environ.get("IDP_LOGIN_SECRET_PREFIX", "").strip()
    if not prefix:
        raise ValueError("IDP_LOGIN_SECRET_PREFIX is not configured")
    return prefix


def login_secret_name(client_id: str) -> str:
    """Secrets Manager name that holds the credentials of the login client *client_id*."""
    return f"{_login_secret_prefix()}{client_id}"


def _login_client_secret(admin: idp_init.KeycloakAdmin, config: idp_init.IdpConfig, client_id: str) -> str:
    current = idp_init.find_login_client(admin, config, client_id)
    if current is None:
        raise ValueError(f"no login client named {client_id!r}")
    return idp_init.read_login_client_secret(admin, config, str(current["id"]))


def _store_login_credentials(config: idp_init.IdpConfig, spec: idp_init.LoginClient, client_secret: str) -> str:
    """Write what the application needs to sign users in: one document, one secret."""
    secret_name = login_secret_name(spec.client_id)
    document = json.dumps(
        {
            "clientId": spec.client_id,
            "clientSecret": client_secret,
            "issuer": config.public_issuer(),
            "redirectUris": sorted(spec.redirect_uris),
            "postLogoutRedirectUris": sorted(spec.post_logout_redirect_uris),
            "backchannelLogoutUri": spec.backchannel_logout_uri,
            "audience": spec.audience,
            # Audiences the application may ask for by scope (``scope=openid email profile <audience>``).
            # An application reads this to learn whether the provider knows a scope before it asks:
            # a request for a scope the provider does not know fails the whole sign-in.
            "optionalAudiences": sorted(spec.optional_audiences),
            "accessTokenLifespanSeconds": spec.access_token_lifespan_s,
        }
    )
    client = _secrets()
    try:
        client.create_secret(
            Name=secret_name,
            SecretString=document,
            Description=f"Client credentials of the login client {spec.client_id}.",
        )
    except client.exceptions.ResourceExistsException:
        client.put_secret_value(SecretId=secret_name, SecretString=document)
    return secret_name


def _refuse_declared(config: idp_init.IdpConfig, client_id: str) -> None:
    """The deployment's own login clients are changed by deploying, not by an operator action."""
    if any(spec.client_id == client_id for spec in config.login_clients):
        raise ValueError(
            f"login client {client_id!r} is declared by the deployment and re-applied on every run; "
            "change the deployment's settings instead"
        )


def _login_client_summary(spec: idp_init.LoginClient) -> dict[str, Any]:
    return {
        "clientId": spec.client_id,
        "redirectUris": sorted(spec.redirect_uris),
        "postLogoutRedirectUris": sorted(spec.post_logout_redirect_uris),
        "backchannelLogoutUri": spec.backchannel_logout_uri,
        "audience": spec.audience,
        "accessTokenLifespanSeconds": spec.access_token_lifespan_s,
        "groups": spec.groups,
        "optionalAudiences": sorted(spec.optional_audiences),
    }


def _ensure_login_client(event: dict[str, Any]) -> dict[str, Any]:
    spec = idp_init.login_client_from_document({key: value for key, value in event.items() if key != "action"})
    config = _config()
    _refuse_declared(config, spec.client_id)
    secret_name = login_secret_name(spec.client_id)
    admin = idp_init.KeycloakAdmin(config)
    internal_id, created = idp_init.ensure_login_client(admin, config, spec)
    _store_login_credentials(config, spec, idp_init.read_login_client_secret(admin, config, internal_id))
    return {
        **_login_client_summary(spec),
        "created": created,
        "issuer": config.public_issuer(),
        "credentialsSecretName": secret_name,
    }


def _login_client_id(event: dict[str, Any]) -> str:
    client_id = event.get("clientId")
    if not isinstance(client_id, str) or not client_id:
        raise ValueError("clientId is required")
    return client_id


def _rotate_login_client(event: dict[str, Any]) -> dict[str, Any]:
    client_id = _login_client_id(event)
    config = _config()
    secret_name = login_secret_name(client_id)
    admin = idp_init.KeycloakAdmin(config)
    current = idp_init.find_login_client(admin, config, client_id)
    if current is None:
        raise ValueError(f"no login client named {client_id!r}")
    # The stored document is rebuilt from the client as it is, with the new secret.
    spec = _login_client_as_stored(admin, config, current)
    _store_login_credentials(config, spec, idp_init.rotate_login_client_secret(admin, config, str(current["id"])))
    return {"clientId": client_id, "rotated": True, "credentialsSecretName": secret_name}


def _login_client_as_stored(
    admin: idp_init.KeycloakAdmin, config: idp_init.IdpConfig, client: dict[str, Any]
) -> idp_init.LoginClient:
    """The settings of an existing login client, read back from the identity provider."""
    attributes = client.get("attributes") or {}
    _s, _h, mappers = admin.request("GET", f"/{idp_init.REALM}/clients/{client['id']}/protocol-mappers/models")
    by_name = {str(mapper.get("name")): mapper for mapper in mappers or []}
    audience_mapper = by_name.get(idp_init.LOGIN_AUDIENCE_MAPPER_NAME)
    post_logout = str(attributes.get("post.logout.redirect.uris") or "")
    return idp_init.LoginClient(
        client_id=str(client["clientId"]),
        redirect_uris=tuple(client.get("redirectUris") or ()),
        post_logout_redirect_uris=tuple(uri for uri in post_logout.split("##") if uri),
        backchannel_logout_uri=str(attributes.get("backchannel.logout.url") or "") or None,
        audience=(audience_mapper or {}).get("config", {}).get("included.custom.audience") or None,
        access_token_lifespan_s=int(attributes.get("access.token.lifespan") or idp_init.LOGIN_ACCESS_TOKEN_LIFESPAN_S),
        groups=idp_init.GROUP_MAPPER_NAME in by_name,
        optional_audiences=idp_init.login_client_optional_audiences(admin, str(client["id"])),
        home_uri=str(client.get("baseUrl") or "") or None,
    )


def _delete_login_client(event: dict[str, Any]) -> dict[str, Any]:
    client_id = _login_client_id(event)
    config = _config()
    _refuse_declared(config, client_id)
    secret_name = login_secret_name(client_id)
    deleted = idp_init.delete_login_client(idp_init.KeycloakAdmin(config), config, client_id)
    client = _secrets()
    with contextlib.suppress(client.exceptions.ResourceNotFoundException):
        client.delete_secret(SecretId=secret_name, ForceDeleteWithoutRecovery=True)
    return {"clientId": client_id, "deleted": deleted}


# ── applications for an account ──────────────────────────────────────────────

APPLICATION_ACTION_KEYS = {
    "list-applications": frozenset({"action", "first", "max", "search", "id"}),
    "approve-application": frozenset({"action", "id", "username", "groups", "by", "grants"}),
    "reject-application": frozenset({"action", "id", "username", "by"}),
    "reject-applications": frozenset({"action", "applications", "by"}),
    "check-applications": frozenset({"action"}),
    "delete-approved-account": frozenset({"action", "id", "username", "by", "grants"}),
}
# What a caller that knows about it says on the two actions that take the data service's grants
# back (``grants.py``): ``"grants": "revoke"``. It changes nothing - the grants are taken back
# whoever asks - but an identity function older than the console refuses the key, so a console that sends it
# never has an account deleted or approved by a function that would have left the grants.
_GRANTS_KEY_VALUE = "revoke"
# What the log keeps of a decision: which account, who decided, and the state of the form.
# Never the list itself, and never the address an applicant typed.
_APPLICATION_LOG_KEYS = (
    "id",
    "username",
    "found",
    "approved",
    "rejected",
    "deleted",
    "grantsRevoked",
    "soleOwnerOf",
    "groups",
    "by",
    "notFound",
    "refused",
    "registration",
)


def _application_settings() -> applications.Settings:
    return applications.settings_from_env(
        dict(os.environ), admin_group=os.environ.get("IDP_ADMIN_GROUP") or idp_init.DEFAULT_ADMIN_GROUP
    )


def _application_action(event: dict[str, Any]) -> dict[str, Any]:
    """Run one of the application actions. Refuses an unknown key before anything is contacted."""
    action = str(event.get("action"))
    allowed = APPLICATION_ACTION_KEYS.get(action)
    if allowed is None:
        raise ValueError(f"not an application action: {action!r}")
    unknown = sorted(set(event) - allowed)
    if unknown:
        raise ValueError(f"{action} does not take {', '.join(unknown)}")
    if event.get("grants", _GRANTS_KEY_VALUE) != _GRANTS_KEY_VALUE:
        raise ValueError(f'{action}: "grants" is "{_GRANTS_KEY_VALUE}" or left out')
    settings = _application_settings()
    config = _config()
    admin = idp_init.KeycloakAdmin(config)
    if action == "list-applications" and "id" in event:
        if set(event) & {"first", "max", "search"}:
            raise ValueError("list-applications takes an id, or first, max and search; not both")
        return applications.find_application(admin, settings, user_id=event.get("id"))
    if action == "list-applications":
        return applications.list_applications(
            admin,
            settings,
            first=event.get("first", 0),
            size=event.get("max", applications.PAGE),
            search=event.get("search"),
        )
    if action == "approve-application":
        return applications.approve_application(
            admin,
            config,
            settings,
            user_id=event.get("id"),
            username=event.get("username"),
            groups=event.get("groups") or (),
            by=event.get("by"),
        )
    if action == "reject-application":
        return applications.reject_application(
            admin, settings, user_id=event.get("id"), username=event.get("username"), by=event.get("by")
        )
    if action == "reject-applications":
        return applications.reject_applications(
            admin, settings, applications=event.get("applications"), by=event.get("by")
        )
    if action == "delete-approved-account":
        return applications.delete_approved_account(
            admin, config, settings, user_id=event.get("id"), username=event.get("username"), by=event.get("by")
        )
    return applications.check_applications(admin)


def _application_log(action: str, result: dict[str, Any]) -> str:
    kept = {key: result[key] for key in _APPLICATION_LOG_KEYS if key in result}
    if "applications" in result:
        kept["count"] = len(result["applications"])
    if "total" in result:
        kept["total"] = result["total"]
    if "unclassified" in result:
        # How many, and for a list their login names: never an address.
        listed = result["unclassified"]
        kept["unclassified"] = listed if isinstance(listed, int) else [entry["username"] for entry in listed]
    return json.dumps({"event": f"idp_{action}", **kept})


def _application_alarm(result: dict[str, Any]) -> str | None:
    """What in *result* a person has to look at, or ``None``: a gate that is not intact, accounts that are neither."""
    registration_state = result.get("registration") or {}
    if registration_state.get("reason") == "gate changed":
        return (
            f"the realm does not hold unapproved accounts back as it must ({registration_state.get('problem')}): "
            "the registration page was closed. Unless the initializer is in the middle of its first run right "
            "now, run it again, and find out who changed the realm"
        )
    if result.get("unclassified"):
        return (
            "accounts that cannot sign in and are not applications (list-applications names them). When it is "
            "every account, the approved role was lost: run the initializer again. Otherwise "
            "add-user gives one its role back, delete-user removes it"
        )
    return None


def _set_applications(event: dict[str, Any]) -> dict[str, Any]:
    unknown = sorted(set(event) - {"action", "open"})
    if unknown:
        raise ValueError(f"set-applications does not take {', '.join(unknown)}; it takes open")
    return applications.set_applications_open(idp_init.KeycloakAdmin(_config()), is_open=event.get("open"))


def applications_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:  # noqa: ARG001
    """The applications function (``<prefix>-<env>-idp-applications``): the six application actions, nothing else.

    The Launchpad console's host is allowed to invoke this function and the read-only one,
    not the administration function. What a caller can make it do is bounded by what the
    six actions do (``applications.py``): list the accounts that wait for approval, let one
    of them sign in, delete one or several of them, have the registration page opened or closed by the
    rule - and delete an account an approval let in, as long as it is still what the
    approval left. It cannot
    be made to touch an account an operator opened or has changed since, an administrator,
    to create an account, to set a password or to add a group the deployment did not list.
    The two actions that end an account or give out an address have the data service take
    back the grants made to that account or address first (``grants.py``): nothing a caller
    names beyond the account decides whose grants those are.
    Every other action, and a CloudFormation event, is refused before anything is read or
    contacted. A schedule invokes it with ``check-applications``.
    """
    action = event.get("action") if isinstance(event, dict) else None
    if action not in APPLICATION_ACTION_KEYS or "RequestType" in event:
        raise ValueError(
            "this function answers list-applications, approve-application, reject-application, "
            "reject-applications, check-applications and delete-approved-account only; every other action "
            "is the administration function's"
        )
    result = _application_action(event)
    logger.info(_application_log(str(action), result))
    # Reported where nobody asked: a person who lists reads the answer itself.
    alarm = _application_alarm(result) if action == "check-applications" else None
    if alarm:
        logger.error(json.dumps({"event": "idp_applications_attention", "action": action, "detail": alarm}))
    return result


def _physical_id(event: dict[str, Any]) -> str:
    return str(event.get("PhysicalResourceId") or f"coa-idp-init-{idp_init.REALM}")


def _run_cloudformation(event: dict[str, Any]) -> dict[str, str]:
    """Do what the CloudFormation event asks and return the resource's attributes."""
    if event["RequestType"] == "Delete":
        return {}
    # The login name of the administrator the previous deployment named: its login name, or,
    # when it gave an e-mail only, that e-mail.
    old = event.get("OldResourceProperties") or {}
    previous = old.get("AdminUsername") or old.get("AdminEmail")
    summary = _initialize(previous_admin=str(previous) if previous else None)
    logger.info(json.dumps({"event": "idp_initialized", **summary}))
    return {
        "Issuer": summary["issuer"],
        "ClientId": summary["clientId"],
        "GroupClaim": summary["groupClaim"],
        "AdminGroup": summary["adminGroup"],
    }


def _send_cloudformation_response(event: dict[str, Any], status: str, data: dict[str, str], reason: str) -> None:
    body = json.dumps(
        {
            "Status": status,
            "Reason": reason[:1000],
            "PhysicalResourceId": _physical_id(event),
            "StackId": event["StackId"],
            "RequestId": event["RequestId"],
            "LogicalResourceId": event["LogicalResourceId"],
            "NoEcho": False,
            "Data": data,
        }
    ).encode()
    # The URL is a pre-signed https S3 URL supplied by CloudFormation.
    request = urllib.request.Request(  # noqa: S310
        event["ResponseURL"], data=body, method="PUT", headers={"Content-Type": "", "Content-Length": str(len(body))}
    )
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310  # nosec B310
        response.read()


def _on_cloudformation(event: dict[str, Any]) -> dict[str, Any]:
    """Run the event and always answer CloudFormation, so a failure never leaves the stack waiting."""
    try:
        data = _run_cloudformation(event)
    except Exception as exc:  # noqa: BLE001 - every failure must reach CloudFormation
        # IdpError and ValueError messages name a step and a status, never a secret; anything
        # else is reported by type only.
        detail = str(exc) if isinstance(exc, (idp_init.IdpError, ValueError)) else type(exc).__name__
        logger.exception("identity provider initialization failed")
        _send_cloudformation_response(event, "FAILED", {}, f"identity provider initialization failed: {detail}")
        return {"Status": "FAILED"}
    _send_cloudformation_response(event, "SUCCESS", data, "ok")
    return {"Status": "SUCCESS", "PhysicalResourceId": _physical_id(event), "Data": data}


def directory_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:  # noqa: ARG001
    """The read-only function (``<prefix>-<env>-idp-directory``): ``get-user`` and nothing else.

    An application that must learn whether a person may still sign in (the Launchpad
    console, after a logout notice and periodically) is allowed to invoke this function,
    not the administration function: whoever can invoke that one can also add, disable and
    delete accounts and clients. Here every other action, and a CloudFormation event, is
    refused before anything is read or contacted. Same code, same answer as the
    administration function's ``get-user``.
    """
    action = event.get("action") if isinstance(event, dict) else None
    if action != "get-user" or "RequestType" in event:
        raise ValueError("this function answers get-user only; every other action is the administration function's")
    result = _get_user(event)
    # Whether somebody was asked about, not who: the address stays out of this function's log.
    logger.info(json.dumps({"event": "idp_directory_get-user", "exists": result["exists"]}))
    return result


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:  # noqa: ARG001
    """Dispatch a CloudFormation custom-resource event or an operator action."""
    if "RequestType" in event:
        return _on_cloudformation(event)
    action = event.get("action")
    if action == "initialize":
        result = _initialize(reset_admin_password=bool(event.get("resetAdminPassword", False)))
    elif action == "add-user":
        result = _add_user(event)
    elif action == "delete-user":
        result = _delete_user(event)
    elif action == "disable-user":
        result = _switch_user(event, enabled=False)
    elif action == "enable-user":
        result = _switch_user(event, enabled=True)
    elif action == "get-user":
        result = _get_user(event)
    elif action == "remove-from-group":
        result = _remove_from_group(event)
    elif action == "add-service-identity":
        result = _add_service_identity(event)
    elif action == "rotate-service-identity":
        result = _rotate_service_identity(event)
    elif action == "disable-service-identity":
        result = _switch_service_identity(event, enabled=False)
    elif action == "enable-service-identity":
        result = _switch_service_identity(event, enabled=True)
    elif action == "delete-service-identity":
        result = _delete_service_identity(event)
    elif action == "set-service-identity-limits":
        result = _set_service_identity_limits(event)
    elif action == "set-service-identity-namespaces":
        result = _set_service_identity_namespaces(event)
    elif action in APPLICATION_ACTION_KEYS:
        result = _application_action(event)
        logger.info(_application_log(str(action), result))
        return result
    elif action == "set-applications":
        result = _set_applications(event)
    elif action == "list-ownerless-grants":
        result = _list_ownerless_grants(event)
        # How many, never who: the answer is the operator's to read, the addresses stay out of the log.
        counts = {"ownerless": len(result["ownerless"]), "held": result["held"], "asked": result["asked"]}
        logger.info(json.dumps({"event": f"idp_{action}", **counts}))
        return result
    elif action == "ensure-login-client":
        result = _ensure_login_client(event)
    elif action == "rotate-login-client":
        result = _rotate_login_client(event)
    elif action == "delete-login-client":
        result = _delete_login_client(event)
    else:
        raise ValueError(
            f"unknown action {action!r}; expected initialize, add-/delete-/disable-/enable-/get-user, "
            "remove-from-group, "
            "add-/rotate-/disable-/enable-/delete-service-identity, set-service-identity-limits, "
            "set-service-identity-namespaces, "
            "ensure-/rotate-/delete-login-client, list-/check-/set-applications, approve-/reject-application, "
            "reject-applications, delete-approved-account, "
            "or list-ownerless-grants"
        )
    logger.info(json.dumps({"event": f"idp_{action}", **result}))
    return result
