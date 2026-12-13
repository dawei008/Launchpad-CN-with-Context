"""EnvName suffix — the backend half of the rule that keeps several Launchpad environments
apart in one account+region.

`resource_name(base)` is the ONE function every place that creates or looks up a fixed
`launchpad-*` resource or stack name goes through: it appends `-<env>` at the END
(`launchpad-gw-t1`, `launchpad-agent-execution-role-cn-northwest-1-t1`), keeping the
`launchpad-` prefix the EC2 ops role's IAM wildcards are scoped to.

There is NO unsuffixed form and no default environment. The unsuffixed names belong to a
frozen environment that shares the account, so an empty environment name is refused
(`validate_env_name`) rather than read as "default": `Settings.env_name` has no default
value and the process does not start without `LAUNCHPAD_ENV_NAME`. The word `default` is
refused as well — the same lists as `scripts/env_guard.py`.

The CDK app (`infra/stacks/naming.py`) and the EC2 template (`infra/ec2/
launchpad-cn-ec2.yaml`, parameter `EnvName`) apply the identical rule with the identical
`ENV_NAME_PATTERN`, so a bad value fails fast in all three layers. The pattern caps the
suffix at three characters because the OpenSearch domain name (28 max) in
`lp-memory-cn-northwest-1-<env>` is the binding service limit.

Model credentials (the Identity API-key providers and SSM parameters holding provider
keys) carry the environment name
too: `app/core/model_credential_names.py`.

Names that are *not* suffixed, deliberately: S3 key prefixes, the local Registry id, and
graft markers / fences in generated code. The OpenSearch domain, its stack and its FGAC
master role are the environment's own and are suffixed like everything else
(`launchpad-memory-domain-<env>`, `lp-memory-<region>-<env>`,
`launchpad-memory-admin-<region>-<env>`).

OpenSearch **index** names are *prefixed* rather than suffixed (`index_name()`):
`launchpad-<env>-memory` / `-jobs` / `-kb-docs` / `-kb-<id>`, and the environment's FGAC
role `launchpad_memory_rw_<env>` is limited to `index_patterns()`. The same rule is
mirrored, byte for byte, into the OpenSearch core block of
`app/services/opensearch_http.py` (and from there into the runtime template and the
extractor Lambda, which read the environment from `LAUNCHPAD_ENV_NAME`);
`tests/test_index_naming.py` pins the two copies together.

This module must not import `app.core.config` at module level — `config.py` imports
`ENV_NAME_PATTERN` from here to validate the setting.
"""

import re

ENV_NAME_ENV_VAR = "LAUNCHPAD_ENV_NAME"
ENV_NAME_MAX_LEN = 3
ENV_NAME_PATTERN = rf"^[a-z][a-z0-9]{{0,{ENV_NAME_MAX_LEN - 1}}}$"
_ENV_NAME_RE = re.compile(ENV_NAME_PATTERN)
# An environment called "kb" would name its indices `launchpad-kb-*`, which is exactly
# the frozen default environment's per-KB index pattern (`launchpad-kb-<id>`). Refused in
# all three layers (CDK context, `Settings.env_name`, the EC2 template's
# `EnvNameIsNotReserved` rule).
RESERVED_ENV_NAMES = frozenset({"kb"})
# The frozen environment: the default one (its name is the EMPTY string, its resources
# carry no suffix). The same lists as `scripts/env_guard.py`
# (`scripts/tests/test_env_guard.py` fails when this copy drifts).
FROZEN_ENV_NAMES = frozenset({"", "default"})

# Tag carried by every per-agent IAM role, so
# `scripts/teardown.py` sweeps only its own environment's orphans.
ENV_TAG_KEY = "launchpad:env"

# The shared ECR repository's base name (CDK `AgentsRepo`, workspace `storage` stage,
# and the `resources["ecr_repo"]` fallback the deployers use when the map lacks it).
ECR_REPO_BASE = "launchpad-agents"


def validate_env_name(value: object) -> str:
    """`value` as a validated env name, or ``ValueError``. An absent or empty value is
    refused: it would name the frozen default environment's resources."""
    text = "" if value is None else str(value)
    if not text:
        raise ValueError(
            f"env_name is required: set {ENV_NAME_ENV_VAR}. Every resource name ends in "
            "-<env_name>, so an empty name is refused; there is no default"
        )
    if text in FROZEN_ENV_NAMES:
        raise ValueError(f"env_name {text!r} is a frozen environment")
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


def current_env_name() -> str:
    """`Settings.env_name` (``LAUNCHPAD_ENV_NAME``), resolved at call time so a test
    can monkeypatch this one function instead of the settings cache."""
    from app.core.config import get_settings

    return get_settings().env_name


def resource_name(base: str, env_name: str | None = None) -> str:
    """The physical name of the fixed resource `base` in this environment.

    `env_name=None` (the normal call) reads `Settings.env_name`; an explicit value is for
    callers that already hold one (tests, the CDK-context consistency check).
    """
    return suffixed(base, current_env_name() if env_name is None else env_name)


def default_ecr_repo() -> str:
    return resource_name(ECR_REPO_BASE)


# ── OpenSearch index names and FGAC scope, per environment ──────────────────────────────

# Base of the per-environment FGAC security role (`memory_bootstrap.py`).
SECURITY_ROLE_BASE = "launchpad_memory_rw"


def _env(env_name: str | None) -> str:
    return validate_env_name(current_env_name() if env_name is None else env_name)


def index_name(base: str, env_name: str | None = None) -> str:
    """The OpenSearch index `base` ("memory", "jobs", "kb-docs", "kb-<id>") of this
    environment: `launchpad-<env>-<base>`.

    This expression is the ONE rule; `app/services/opensearch_http.py::index_name`
    carries the identical body for the runtime template and the extractor Lambda, which
    cannot import `app.*` (pinned by `tests/test_index_naming.py`).
    """
    env_name = _env(env_name)
    return f"launchpad-{env_name}-{base}"


def memory_index(env_name: str | None = None) -> str:
    return index_name("memory", env_name)


def jobs_index(env_name: str | None = None) -> str:
    return index_name("jobs", env_name)


def kb_docs_index(env_name: str | None = None) -> str:
    return index_name("kb-docs", env_name)


def kb_index(kb_id: str, env_name: str | None = None) -> str:
    return index_name(f"kb-{kb_id.lower()}", env_name)


def index_patterns(env_name: str | None = None) -> list[str]:
    """The FGAC `index_patterns` of this environment's security role — everything
    `index_name()` can produce for it and nothing another environment's can.

    An environment owns exactly its `launchpad-<env>-` prefix. The `-` after the env name
    is what keeps `launchpad-t1-*` from matching `launchpad-t10-…`.
    """
    return [f"launchpad-{_env(env_name)}-*"]


def security_role_name(env_name: str | None = None) -> str:
    """`launchpad_memory_rw_<env>` (OpenSearch role names allow `_`, and the base already
    uses it)."""
    return f"{SECURITY_ROLE_BASE}_{_env(env_name)}"


AGENT_SECURITY_ROLE_BASE = "launchpad_memory_agent"


def agent_security_role_name(agent_id: str, env_name: str | None = None) -> str:
    """`launchpad_memory_agent_<env>_<agent id>`: the security role of ONE agent on the
    memory index (read-only, with document-level security on its own actors' records)."""
    if not re.fullmatch(r"[A-Za-z0-9-]+", agent_id or ""):
        raise ValueError("an agent's security role is named after its id")
    return f"{AGENT_SECURITY_ROLE_BASE}_{_env(env_name)}_{agent_id}"
