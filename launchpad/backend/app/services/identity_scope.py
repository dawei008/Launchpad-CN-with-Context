"""The Identity credentials an environment-wide role may read: this environment's only.

The token vault and its Secrets Manager secrets are the account's, shared by every
Launchpad environment in it. Three kinds of role are not scoped to one agent's exact
credentials: the gateway role, the shared execution role, and the "my agent uses a
gateway" statement of a per-agent role. Granted the whole vault (`Resource: "*"`, secrets
`bedrock-agentcore-identity!*`), an agent or gateway of one environment could fetch
another environment's model keys and Connections.

They are granted by NAME instead, which is why names carry the environment:

    model credentials   launchpad-*-<env>        (core/model_credential_names.py)
    Connections         lpconn-<env>-*           (core/connection_names.py)

Identity authorises some calls against the vault rather than the provider the call names,
so the provider ARNs alone would not be a boundary; the Secrets Manager
resources are, because the key material is read from the secret with the caller's own
permissions. Both are listed. The workload-token actions take no credential and stay
unscoped.

The environment name comes from `model_credential_names.credential_env()`: there is no
form of these grants without one. The CDK twin is `infra/stacks/credential_names.py`.
"""

from app.core import connection_names, model_credential_names

CREDENTIAL_ACTIONS = (
    "bedrock-agentcore:GetResourceApiKey",
    "bedrock-agentcore:GetResourceOauth2Token",
)


def _families(*, model_credentials: bool) -> tuple[list[str], list[str]]:
    """(api-key provider globs, oauth2 provider globs) of this environment."""
    env_name = model_credential_names.credential_env()
    connections = f"{connection_names.CONNECTION_PREFIX}{env_name}-*"
    api_key = [connections]
    if model_credentials:
        api_key.insert(0, model_credential_names.credential_provider_glob())
    return api_key, [connections]


def provider_arns(agentcore: str, *, model_credentials: bool) -> list[str]:
    """The credential-provider ARNs of this environment under ``agentcore``
    (`arn:<partition>:bedrock-agentcore:<region>:<account>`)."""
    api_key, oauth2 = _families(model_credentials=model_credentials)
    vault = f"{agentcore}:token-vault/default"
    return (
        [f"{vault}/apikeycredentialprovider/{glob}" for glob in api_key]
        + [f"{vault}/oauth2credentialprovider/{glob}" for glob in oauth2]
    )


def secret_arns(secretsmanager: str, *, model_credentials: bool) -> list[str]:
    """The vault secrets of this environment's credentials under ``secretsmanager``
    (`arn:<partition>:secretsmanager:<region>:<account>`). A secret is named
    `<provider name>-<random>`, hence the trailing `-*`."""
    api_key, oauth2 = _families(model_credentials=model_credentials)
    base = f"{secretsmanager}:secret:bedrock-agentcore-identity!default"
    return (
        [f"{base}/apikey/{glob}-*" for glob in api_key]
        + [f"{base}/oauth2/{glob}-*" for glob in oauth2]
    )


def token_resources(agentcore: str, workload_identity: str, *, model_credentials: bool
                    ) -> list[str]:
    """What a credential fetch is authorised against: the vault, the workload-identity
    directory, the caller's workload identity (``workload_identity`` — an ARN or a glob
    under the directory) and this environment's providers."""
    return [
        f"{agentcore}:token-vault/default",
        f"{agentcore}:workload-identity-directory/default",
        workload_identity,
        *provider_arns(agentcore, model_credentials=model_credentials),
    ]
