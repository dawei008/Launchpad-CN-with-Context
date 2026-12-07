"""Names of Connections — the credentials members create for tool auth and gateway targets.

A Connection is an AgentCore Identity credential provider (API key or OAuth2) in the one
token vault of the account and region, which every Launchpad environment there shares. Two
roles that are not per agent must read them: the gateway role (a gateway target's outbound
credential) and the shared execution role (the fallback when per-agent roles are off). To
give those roles this environment's Connections and nothing else, IAM needs something in
the ARN to match on, so a Connection's name starts with the environment:

    lpconn-<env>-<the name the member typed>

A prefix, not the `-<env>` suffix the rest of the platform uses: the key material sits in a
Secrets Manager secret named `…/apikey/<provider name>-<random>`, and a suffix would need a
wildcard in the MIDDLE of that name (`*-<env>-*`), which also matches another environment's
`crm-<env>-prod`. A prefix is anchored at the start on both ARNs:

    …:token-vault/default/apikeycredentialprovider/lpconn-<env>-*
    …:secret:bedrock-agentcore-identity!default/apikey/lpconn-<env>-*

`connection_name` is applied when a Connection is created; `owns_connection` is checked
wherever a Connection is USED (a tool's auth, a gateway target), so a per-agent role is
never granted, and a gateway target never bound to, a provider of another environment or a
model credential. The CDK copy of the two globs is `infra/stacks/credential_names.py`.

There is no form without an environment name: every function here raises for an empty or
frozen name (`naming.validate_env_name`) instead of leaving the name unprefixed, which
would make every provider in the vault "this environment's". The hub does not start in
that state either (`Settings.env_name` is required), and the CDK app, the host template
and the scripts refuse it.

Pure: imports `app.core.naming` only.
"""

from app.core import naming

CONNECTION_PREFIX = "lpconn-"
# AgentCore Identity's limit on a credential provider name.
MAX_NAME_LENGTH = 128


def _env() -> str:
    return naming.validate_env_name(naming.current_env_name())


def connection_prefix() -> str:
    """`lpconn-<env>-`."""
    return f"{CONNECTION_PREFIX}{_env()}-"


def connection_name(requested: str) -> str:
    """The provider name of the Connection a member asked to call ``requested``: the
    environment prefix is added unless the name already carries it."""
    prefix = connection_prefix()
    return requested if requested.startswith(prefix) else f"{prefix}{requested}"


def owns_connection(name: str | None) -> bool:
    """Whether ``name`` is one of this environment's Connections."""
    prefix = connection_prefix()
    return bool(name) and str(name).startswith(prefix) and len(str(name)) > len(prefix)


def connection_glob() -> str:
    """The IAM / display wildcard covering exactly this environment's Connections."""
    return f"{connection_prefix()}*"
