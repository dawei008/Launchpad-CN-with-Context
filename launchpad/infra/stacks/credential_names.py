"""The CDK copy of the environment's credential names.

Model credentials and Connections live in the ONE AgentCore Identity token vault of the
account and region, which every Launchpad environment there shares, and their key material
in Secrets Manager secrets of the same account. A role is given an environment's
credentials by name, so the names carry the environment:

    model credentials   launchpad-<provider>-<env>   backend app/core/model_credential_names.py
    Connections         lpconn-<env>-<name>          backend app/core/connection_names.py

Nothing here has an unsuffixed form: without an environment name a stack names no model
credential and grants no credential access (the CDK app refuses to synthesize that state
anyway, `naming.require_deployable_context`). The backend twin of the two resource lists
is `app/services/identity_scope.py`; `backend/tests/test_identity_scope.py` loads this file
and fails when the two disagree.

Pure Python, no CDK import, so that test can load it.
"""

CONNECTION_PREFIX = "lpconn-"


def model_credential_family(env_name: str) -> str:
    """The wildcard covering exactly `env_name`'s model credentials (`launchpad-*-<env>`):
    never `*`, never another environment's. Empty when there is no environment name."""
    return f"launchpad-*-{env_name}" if env_name else ""


def connection_family(env_name: str) -> str:
    """The wildcard covering exactly `env_name`'s Connections (`lpconn-<env>-*`). Empty
    when there is no environment name."""
    return f"{CONNECTION_PREFIX}{env_name}-*" if env_name else ""


def _families(env_name: str, *, model_credentials: bool) -> tuple[list[str], list[str]]:
    connections = connection_family(env_name)
    api_key = [connections]
    if model_credentials:
        api_key.insert(0, model_credential_family(env_name))
    return api_key, [connections]


def provider_arns(agentcore: str, env_name: str, *, model_credentials: bool) -> list[str]:
    """The credential-provider ARNs of `env_name` under `agentcore`
    (`arn:<partition>:bedrock-agentcore:<region>:<account>`); empty without a name."""
    if not env_name:
        return []
    api_key, oauth2 = _families(env_name, model_credentials=model_credentials)
    vault = f"{agentcore}:token-vault/default"
    return (
        [f"{vault}/apikeycredentialprovider/{glob}" for glob in api_key]
        + [f"{vault}/oauth2credentialprovider/{glob}" for glob in oauth2]
    )


def secret_arns(secretsmanager: str, env_name: str, *, model_credentials: bool) -> list[str]:
    """The vault secrets of `env_name`'s credentials under `secretsmanager`
    (`arn:<partition>:secretsmanager:<region>:<account>`); empty without a name. A secret
    is named `<provider name>-<random>`, hence the trailing `-*`."""
    if not env_name:
        return []
    api_key, oauth2 = _families(env_name, model_credentials=model_credentials)
    base = f"{secretsmanager}:secret:bedrock-agentcore-identity!default"
    return (
        [f"{base}/apikey/{glob}-*" for glob in api_key]
        + [f"{base}/oauth2/{glob}-*" for glob in oauth2]
    )


def token_resources(
    agentcore: str, workload_identity: str, env_name: str, *, model_credentials: bool
) -> list[str]:
    """What a credential fetch is authorised against: the vault, the workload-identity
    directory, the caller's workload identity and `env_name`'s providers; empty without
    a name."""
    if not env_name:
        return []
    return [
        f"{agentcore}:token-vault/default",
        f"{agentcore}:workload-identity-directory/default",
        workload_identity,
        *provider_arns(agentcore, env_name, model_credentials=model_credentials),
    ]
