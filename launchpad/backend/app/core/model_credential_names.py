"""Names of model-provider credentials. Every one carries the environment name.

Two kinds of account-level object hold a model provider's API key: an AgentCore Identity
API-key credential provider and an SSM SecureString parameter. Several Launchpad
environments can live in one account and region, and the console registers, replaces and
deletes these objects, so a name that only depended on the provider name would be shared
by every environment: entering a key in one would overwrite the other's.

The rule, the same for an administrator's provider and a member's personal provider:

    Identity provider   launchpad-<provider>-<env>
    SSM parameter       launchpad-<provider>-<env>-api-key
    personal            launchpad-user-<user id>-<provider>-<env>[-api-key]

The environment name is the last segment (before `-api-key`), and it never contains a
hyphen (`naming.ENV_NAME_PATTERN`), so the names of two environments are disjoint whatever
the provider is called. There is no unsuffixed form: an empty environment name is refused
(`EnvNameRequiredError`) instead of falling back to a name another environment may own.

`owns_*` / `require_own_*` are the second half: every call that writes, deletes or reads
one of these objects checks the name it was handed against this environment first, so a
name that reached it some other way (a ledger restored from another environment, a
hand-edited row) is refused rather than acted on.

One name outside the rule may be READ: the model gateway belongs to no environment, and a
deployment may name one SecureString the operator already has as the place its key is kept
(`Settings.model_key_parameter`, `operator_ssm_parameter`). `reads_ssm_parameter` /
`require_readable_ssm_parameter` accept it beside this environment's own names; nothing
makes it owned, so no write, tag or delete ever names it.

Pure: imports `app.core.naming` only (and the settings at call time), so
`schemas/model_catalog.py` may use it.
"""

import re

from app.core import naming

PREFIX = "launchpad-"
SSM_SUFFIX = "-api-key"
_NAME_BODY = r"[a-z0-9-]+"


class EnvNameRequiredError(ValueError):
    """A model credential name was asked for while the environment name is empty."""

    def __init__(self) -> None:
        super().__init__(
            "the environment name is empty: model credential names carry it "
            f"(launchpad-<provider>-<env>), so set {naming.ENV_NAME_ENV_VAR} before any "
            "model credential is named, registered, replaced or deleted"
        )


class ForeignCredentialError(ValueError):
    """A credential name that is not this environment's was about to be used."""

    def __init__(self, kind: str, name: str, expected: str) -> None:
        self.kind = kind
        self.name = name
        self.expected = expected
        super().__init__(
            f"{kind} {name!r} is not this environment's (expected {expected}); "
            "it is left untouched"
        )


def credential_env() -> str:
    """This environment's name, or `EnvNameRequiredError` when it is empty."""
    env_name = naming.current_env_name()
    if not env_name:
        raise EnvNameRequiredError
    return naming.validate_env_name(env_name)


def credential_provider_name(provider_name: str) -> str:
    """The Identity API-key provider of the registry provider ``provider_name``."""
    return f"{PREFIX}{provider_name}-{credential_env()}"


def ssm_parameter_name(provider_name: str) -> str:
    """The SSM SecureString holding the key of the registry provider ``provider_name``."""
    return f"{credential_provider_name(provider_name)}{SSM_SUFFIX}"


def owner_credential_provider_name(user_id: str | None, provider_name: str) -> str:
    """The Identity provider of a PERSONAL provider: `launchpad-user-<users.id>-<name>-<env>`
    (the owner's id keeps two members' same-named providers apart; a creator without a
    `users` row, the config admin, gets the plain name). Within Identity's 128-character
    `[a-zA-Z0-9_-]+` rule."""
    if not user_id:
        return credential_provider_name(provider_name)
    if not re.fullmatch(_NAME_BODY, user_id):
        # the name must pass this module's own `owns_*` checks, which accept [a-z0-9-] only
        raise ValueError(
            f"user id {user_id!r} cannot be part of a credential name (lowercase letters, "
            "digits and hyphens only)"
        )
    return credential_provider_name(f"user-{user_id}-{provider_name}")


def owner_ssm_parameter_name(user_id: str | None, provider_name: str) -> str:
    return f"{owner_credential_provider_name(user_id, provider_name)}{SSM_SUFFIX}"


def credential_provider_glob() -> str:
    """The IAM / display wildcard covering exactly this environment's Identity providers."""
    return f"{PREFIX}*-{credential_env()}"


def ssm_parameter_glob() -> str:
    """The IAM / display wildcard covering exactly this environment's SSM parameters."""
    return f"{credential_provider_glob()}{SSM_SUFFIX}"


def owns_credential_provider(name: str | None) -> bool:
    env_name = re.escape(credential_env())
    return re.fullmatch(rf"{re.escape(PREFIX)}{_NAME_BODY}-{env_name}", name or "") is not None


def owns_ssm_parameter(name: str | None) -> bool:
    env_name = re.escape(credential_env())
    return re.fullmatch(
        rf"{re.escape(PREFIX)}{_NAME_BODY}-{env_name}{re.escape(SSM_SUFFIX)}", name or ""
    ) is not None


def require_own_credential_provider(name: str | None) -> str:
    """``name`` when it is one of this environment's Identity providers, else
    `ForeignCredentialError`. Called before every create, rotate and delete."""
    if not owns_credential_provider(name):
        raise ForeignCredentialError(
            "Identity credential provider", str(name or ""), credential_provider_glob())
    return str(name)


def require_own_ssm_parameter(name: str | None) -> str:
    """``name`` when it is one of this environment's SSM parameters, else
    `ForeignCredentialError`. Called before every write and delete."""
    if not owns_ssm_parameter(name):
        raise ForeignCredentialError("SSM parameter", str(name or ""), ssm_parameter_glob())
    return str(name)


def operator_ssm_parameter() -> str:
    """The operator's own SecureString the deployment named as the model gateway's key
    (`Settings.model_key_parameter`), or ``""``. Resolved at call time, like the
    environment name."""
    from app.core.config import get_settings

    return get_settings().model_key_parameter


def reads_ssm_parameter(name: str | None) -> bool:
    """Whether this environment may read ``name``: one of its own parameters, or the
    operator's."""
    if owns_ssm_parameter(name):
        return True
    given = operator_ssm_parameter()
    return bool(given) and name == given


def require_readable_ssm_parameter(name: str | None) -> str:
    """``name`` when this environment may read it, else `ForeignCredentialError`. Called
    before every read."""
    if not reads_ssm_parameter(name):
        given = operator_ssm_parameter()
        expected = ssm_parameter_glob() + (f" or {given}" if given else "")
        raise ForeignCredentialError("SSM parameter", str(name or ""), expected)
    return str(name)
