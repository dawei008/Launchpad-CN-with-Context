"""EnvName suffix — the one rule that keeps several Launchpad environments apart in one
account+region.

Every fixed physical name the CDK app creates (stack names, role/bucket/repo/project/
function/queue/domain names, SSM paths) is passed through `suffixed()` and ends in
`-<env_name>`, keeping the `launchpad-` prefix the EC2 ops role's IAM wildcards
(`role/launchpad-*`, `repository/launchpad-*`, `project/launchpad-*`,
`launchpad-memory-extract-*`) match on. There is NO unsuffixed form: the unsuffixed names
belong to a frozen default environment that may share the account, so an empty environment
name is refused everywhere (`validate_env_name`) instead of meaning "default".

The backend (`backend/app/core/naming.py`) and the EC2 template
(`infra/ec2/launchpad-cn-ec2.yaml`, parameter `EnvName`) apply the identical rule and
the identical `ENV_NAME_PATTERN`, so a bad value fails fast in all three layers.

Why at most three characters: every environment owns its OpenSearch domain
`lp-memory-<region>-<env>`, and domain names are capped at 28 characters
(`lp-memory-cn-northwest-1-` is already 25).

OpenSearch *index* names are prefixed per environment by the backend
(`app/core/naming.py::index_name`), never by the CDK app.
"""

import re

ENV_NAME_CONTEXT_KEY = "env_name"
ENV_NAME_MAX_LEN = 3
ENV_NAME_PATTERN = rf"^[a-z][a-z0-9]{{0,{ENV_NAME_MAX_LEN - 1}}}$"
_ENV_NAME_RE = re.compile(ENV_NAME_PATTERN)
# "kb" would give an environment the index prefix `launchpad-kb-`, the frozen default
# environment's per-KB index pattern. Same set as
# `backend/app/core/naming.py::RESERVED_ENV_NAMES` and the EC2 template's
# `EnvNameIsNotReserved` rule.
RESERVED_ENV_NAMES = frozenset({"kb"})


def validate_env_name(value: object) -> str:
    """`value` as a validated env name, or ``ValueError``. An absent or empty value is
    refused: it would name the frozen default environment's resources."""
    text = "" if value is None else str(value)
    if not text:
        raise ValueError(
            "env_name is required: pass -c env_name=<name>. Every resource name ends in "
            "-<env_name>, so an empty name is refused; there is no default"
        )
    if not _ENV_NAME_RE.fullmatch(text):
        raise ValueError(
            f"env_name {text!r} is invalid: it must match {ENV_NAME_PATTERN} "
            f"(1-{ENV_NAME_MAX_LEN} lowercase letters and digits, the first a letter)"
        )
    if text in RESERVED_ENV_NAMES:
        raise ValueError(
            f"env_name {text!r} is reserved: its index prefix `launchpad-{text}-` would "
            "also be the shape of a knowledge-base index named without an environment "
            "(`launchpad-kb-<id>`)"
        )
    return text


def suffixed(base: str, env_name: str) -> str:
    """``f"{base}-{env_name}"`` — always; an empty `env_name` is refused."""
    return f"{base}-{validate_env_name(env_name)}"


def env_name_from_context(node) -> str:
    """The validated `env_name` CDK context value of `node` (an `App` or `Stack` node)."""
    return validate_env_name(node.try_get_context(ENV_NAME_CONTEXT_KEY))


# The frozen environment: the default one (its name is the EMPTY string, its stacks and
# resources carry no suffix). The same refusals as
# scripts/env_guard.py and the EC2 template's `EnvNameIsNamedAndNotFrozen` rule
# (scripts/tests/test_env_guard.py fails when this copy drifts).
FROZEN_ENV_NAMES = frozenset({"", "default"})


def require_deployable_context(node) -> str:
    """The gate at the CDK app's entry point (`app.py`): the env name of a deployable
    synthesis, or ``ValueError``.

    `cdk deploy --all` deploys whatever the app synthesizes, so `-c env_name=<name>` must
    be given explicitly and must not name a frozen environment; nothing is defaulted. The
    stacks could not be built without it either (`validate_env_name`); the gate makes the
    refusal the first thing that happens and words it for the operator.
    """
    env_name = node.try_get_context(ENV_NAME_CONTEXT_KEY)
    text = "" if env_name is None else str(env_name)
    if text in FROZEN_ENV_NAMES:
        shown = repr(text) if text else "empty"
        raise ValueError(
            f"env_name is {shown}: that is a frozen environment. Pass -c env_name=<name>; "
            "there is no default"
        )
    return validate_env_name(text)
