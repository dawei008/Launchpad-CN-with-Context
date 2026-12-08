"""Refuse to operate on the frozen environments that share the account.

An environment can live in the same account and region as a frozen `default`
environment, and the two are separated by names only. Every script that deploys,
updates or deletes therefore takes its environment name explicitly and passes it
through `require_env_name` before its first AWS call: an empty name IS the frozen
default environment (no suffix), so "not given" must never mean "default".

Standard library only: imported by scripts that run before any dependency is installed.
The bash scripts (`scripts/host-update.sh`, `scripts/install_policy_host.sh`,
`scripts/rotate-admin-password.sh`, `infra/ec2/bootstrap-host.sh`) carry the same lists inline;
`scripts/tests/test_env_guard.py` fails when a copy drifts.

The frozen names have one source for the whole repository: `platform/guard`
(`frozen-environments.json`). A Launchpad host checks out `launchpad/` alone, so the
lists below are a literal copy of it rather than a read at run time; the same test fails
when they differ from that list in either direction. Change the list there first.
"""

from __future__ import annotations

import re

# The first character is a letter. Environments of one account and region are kept apart
# by the `-<env>` their names END in, and a name without a suffix ends in its region
# (`…-cn-northwest-1`): a name of digits only would make `*-1` match those — the IAM
# patterns of a host's role, the permissions boundary, the back-fill of
# scripts/role_boundary.py. Same literal in the two templates,
# backend/app/core/naming.py, infra/stacks/naming.py and the shell scripts.
ENV_NAME_PATTERN = r"[a-z][a-z0-9]{0,2}"
# `kb`: its index prefix `launchpad-kb-` overlaps the default environment's indices.
RESERVED_ENV_NAMES = frozenset({"kb"})
# The frozen environments. The default environment's name is the EMPTY string; the
# literal words are listed so that typing its nickname is refused with the same reason.
FROZEN_ENV_NAMES = frozenset({"", "default"})
# The frozen default environment's stacks: unsuffixed, so no named environment owns them.
FROZEN_STACK_NAMES = frozenset({
    "launchpad-cn-ec2",
    "launchpad-cn-console-nlb",
    "launchpad-base",
    "launchpad-memory",
    "launchpad-memory-domain",
})


class FrozenEnvironmentError(ValueError):
    """The requested target is missing, or is one of the frozen environments."""


def require_env_name(value: object, *, source: str) -> str:
    """`value` as a usable environment name, or `FrozenEnvironmentError`.

    `source` names where the value came from (a flag, a config key, an environment
    variable) so the refusal says what to set.
    """
    text = "" if value is None else str(value)
    if text in FROZEN_ENV_NAMES:
        shown = repr(text) if text else "empty"
        raise FrozenEnvironmentError(
            f"{source} is {shown}: that is a frozen environment. Name the environment "
            "to operate on explicitly; there is no default"
        )
    if not re.fullmatch(ENV_NAME_PATTERN, text):
        raise FrozenEnvironmentError(
            f"{source} {text!r} is not an environment name "
            "(1-3 lowercase letters/digits, the first a letter)"
        )
    if text in RESERVED_ENV_NAMES:
        raise FrozenEnvironmentError(f"{source} {text!r} is a reserved environment name")
    return text


def require_stack_name(value: object, env_name: str, *, source: str) -> str:
    """`value` as a stack name owned by `env_name`: it must end in `-<env_name>` and
    must not be one of the frozen default environment's stacks."""
    text = "" if value is None else str(value)
    if not text:
        raise FrozenEnvironmentError(f"{source} is empty: name the stack explicitly")
    if text in FROZEN_STACK_NAMES:
        raise FrozenEnvironmentError(
            f"{source} {text!r} is a stack name without an environment name; no named "
            "environment owns it"
        )
    if not text.endswith(f"-{env_name}"):
        raise FrozenEnvironmentError(
            f"{source} {text!r} must end in '-{env_name}' (the environment it belongs to)"
        )
    return text
