"""The base stack's two shared roles read this environment's Identity credentials only.

The token vault and its Secrets Manager secrets belong to the account, and several
Launchpad environments share it. Granted the whole vault (`GetResourceApiKey` /
`GetResourceOauth2Token` on `*`, `GetSecretValue` on `bedrock-agentcore-identity!*`), the
shared execution role and the gateway role would let an agent or gateway of one
environment fetch another environment's model keys and Connections. They are granted
by name — model credentials `launchpad-*-<env>`, Connections `lpconn-<env>-*`
(`stacks/credential_names.py`) — and nothing without an environment name.
"""

import fnmatch
import json

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Template

from stacks import credential_names
from stacks.base_stack import LaunchpadBaseStack

ACCOUNT = "111111111111"
REGION = "cn-northwest-1"
CREDENTIAL_ACTIONS = {
    "bedrock-agentcore:GetResourceApiKey", "bedrock-agentcore:GetResourceOauth2Token",
}


def _stack(env_name: str) -> LaunchpadBaseStack:
    app = cdk.App(context={"env_name": env_name} if env_name else {})
    stack_id = f"launchpad-base-{env_name}" if env_name else "launchpad-base"
    return LaunchpadBaseStack(app, stack_id, env=cdk.Environment(account=ACCOUNT, region=REGION))


@pytest.fixture(scope="module")
def named() -> dict:
    return Template.from_stack(_stack("v3")).to_json()


def _render(resource) -> str:
    """One Resource entry as a string (Fn::Join pieces concatenated, tokens as `*`-free
    placeholders so a glob test cannot be satisfied by a token)."""
    if isinstance(resource, dict) and "Fn::Join" in resource:
        sep, parts = resource["Fn::Join"]
        return sep.join(p if isinstance(p, str) else "aws-cn" for p in parts)
    return resource if isinstance(resource, str) else json.dumps(resource)


def _statements(body: dict, role_fragment: str | None = None) -> list[dict]:
    out = []
    for res in body["Resources"].values():
        if res["Type"] != "AWS::IAM::Policy":
            continue
        roles = json.dumps(res["Properties"]["Roles"])
        if role_fragment is not None and role_fragment not in roles:
            continue
        out.extend(res["Properties"]["PolicyDocument"]["Statement"])
    return out


def _actions(statement: dict) -> set[str]:
    actions = statement["Action"]
    return set(actions if isinstance(actions, list) else [actions])


def _resources(statement: dict) -> list[str]:
    raw = statement["Resource"]
    return [_render(r) for r in (raw if isinstance(raw, list) else [raw])]


def _sid(statements: list[dict], sid: str) -> dict:
    [statement] = [s for s in statements if s.get("Sid") == sid]
    return statement


VAULT = f"arn:aws-cn:bedrock-agentcore:{REGION}:{ACCOUNT}:token-vault/default"
SECRETS = (
    f"arn:aws-cn:secretsmanager:{REGION}:{ACCOUNT}:secret:bedrock-agentcore-identity!default"
)
DIRECTORY = f"arn:aws-cn:bedrock-agentcore:{REGION}:{ACCOUNT}:workload-identity-directory/default"


def test_the_names_carry_the_environment_and_have_no_unnamed_form():
    assert not hasattr(credential_names, "model_credential")  # no built-in provider
    assert credential_names.model_credential_family("v3") == "launchpad-*-v3"
    assert credential_names.connection_family("v3") == "lpconn-v3-*"
    for fn in (credential_names.model_credential_family, credential_names.connection_family):
        assert fn("") == ""
    assert credential_names.provider_arns("arn:x", "", model_credentials=True) == []
    assert credential_names.secret_arns("arn:x", "", model_credentials=True) == []
    assert credential_names.token_resources("arn:x", "w", "", model_credentials=True) == []


def test_the_execution_role_fetches_this_environments_credentials_only(named: dict):
    statements = _statements(named, "AgentExecutionRole")
    data_plane = _sid(statements, "AgentCoreDataPlane")
    assert not (_actions(data_plane) & CREDENTIAL_ACTIONS)  # none of them is in the `*` statement
    fetch = _sid(statements, "IdentityCredentials")
    assert _actions(fetch) == CREDENTIAL_ACTIONS
    assert _resources(fetch) == [
        VAULT, DIRECTORY, f"{DIRECTORY}/workload-identity/*",
        f"{VAULT}/apikeycredentialprovider/launchpad-*-v3",
        f"{VAULT}/apikeycredentialprovider/lpconn-v3-*",
        f"{VAULT}/oauth2credentialprovider/lpconn-v3-*",
    ]
    secrets = _sid(statements, "IdentityVaultSecrets")
    assert _actions(secrets) == {"secretsmanager:GetSecretValue"}
    assert _resources(secrets) == [
        f"{SECRETS}/apikey/launchpad-*-v3-*",
        f"{SECRETS}/apikey/lpconn-v3-*-*",
        f"{SECRETS}/oauth2/lpconn-v3-*-*",
    ]


def test_the_gateway_role_reads_connections_and_never_a_model_credential(named: dict):
    statements = _statements(named, "GatewayRole")
    fetch = _sid(statements, "IdentityVault")
    assert _actions(fetch) == CREDENTIAL_ACTIONS
    assert _resources(fetch) == [
        VAULT, DIRECTORY, f"{DIRECTORY}/workload-identity/*",
        f"{VAULT}/apikeycredentialprovider/lpconn-v3-*",
        f"{VAULT}/oauth2credentialprovider/lpconn-v3-*",
    ]
    secrets = _sid(statements, "IdentitySecrets")
    assert _resources(secrets) == [
        f"{SECRETS}/apikey/lpconn-v3-*-*", f"{SECRETS}/oauth2/lpconn-v3-*-*",
    ]
    assert "launchpad-" not in json.dumps([fetch["Resource"], secrets["Resource"]])
    # the workload token carries no credential and stays on `*`
    assert _resources(_sid(statements, "WorkloadToken")) == ["*"]


# What the other environments of the account keep in the same vault.
OTHERS = {
    "provider": [
        "apikeycredentialprovider/launchpad-modelgw",       # the unsuffixed default
        "apikeycredentialprovider/launchpad-litellm",
        "apikeycredentialprovider/launchpad-litellm-p9",            # another named one
        "apikeycredentialprovider/lpconn-p9-crm-key",
        "apikeycredentialprovider/team-key",                        # a default Connection
        "apikeycredentialprovider/crm-v3-prod",
        "oauth2credentialprovider/team-idp",
        "oauth2credentialprovider/lpconn-p9-team-idp",
    ],
    "secret": [
        "apikey/launchpad-modelgw-AbCdEf", "apikey/launchpad-litellm-AbCdEf",
        "apikey/launchpad-litellm-p9-AbCdEf", "apikey/lpconn-p9-crm-key-AbCdEf",
        "apikey/team-key-AbCdEf", "apikey/crm-v3-prod-AbCdEf", "oauth2/team-idp-AbCdEf",
        "oauth2/lpconn-p9-team-idp-AbCdEf",
    ],
}
OWN = {
    "provider": [
        "apikeycredentialprovider/launchpad-modelgw-v3",
        "apikeycredentialprovider/launchpad-litellm-v3",
        "apikeycredentialprovider/lpconn-v3-crm-key",
        "oauth2credentialprovider/lpconn-v3-team-idp",
    ],
    "secret": [
        "apikey/launchpad-modelgw-v3-AbCdEf", "apikey/launchpad-litellm-v3-AbCdEf",
        "apikey/lpconn-v3-crm-key-AbCdEf", "oauth2/lpconn-v3-team-idp-AbCdEf",
    ],
}


def _allows(statements: list[dict], action: str, arn: str) -> bool:
    return any(
        s["Effect"] == "Allow"
        and any(fnmatch.fnmatchcase(action, a) for a in _actions(s))
        and any(fnmatch.fnmatchcase(arn, r) for r in _resources(s))
        for s in statements
    )


@pytest.mark.parametrize("role", ["AgentExecutionRole", "GatewayRole"])
def test_no_role_of_the_stack_reaches_another_environments_credentials(named: dict, role: str):
    """Evaluated the way IAM does (action glob, resource glob), against names of the shapes
    other environments of an account use — including a default Connection whose name
    merely CONTAINS this environment's name (`crm-v3-prod`)."""
    statements = _statements(named, role)
    for tail in OTHERS["provider"]:
        for action in CREDENTIAL_ACTIONS:
            assert not _allows(statements, action, f"{VAULT}/{tail}"), (role, action, tail)
    for tail in OTHERS["secret"]:
        assert not _allows(statements, "secretsmanager:GetSecretValue", f"{SECRETS}/{tail}"), (
            role, tail)


def test_each_role_still_reaches_what_it_needs(named: dict):
    """Tool auth must keep working: the gateway role reads every Connection of this
    environment, the execution role those and the model credentials."""
    execution = _statements(named, "AgentExecutionRole")
    gateway = _statements(named, "GatewayRole")
    for tail, secret in zip(OWN["provider"], OWN["secret"], strict=True):
        action = ("bedrock-agentcore:GetResourceOauth2Token" if tail.startswith("oauth2")
                  else "bedrock-agentcore:GetResourceApiKey")
        assert _allows(execution, action, f"{VAULT}/{tail}"), tail
        assert _allows(execution, "secretsmanager:GetSecretValue", f"{SECRETS}/{secret}"), tail
        is_connection = "/lpconn-v3-" in tail
        assert _allows(gateway, action, f"{VAULT}/{tail}") is is_connection, tail
        assert _allows(
            gateway, "secretsmanager:GetSecretValue", f"{SECRETS}/{secret}") is is_connection
    for role in (execution, gateway):
        # what the service authorises alongside the provider: vault, directory, identity
        for arn in (VAULT, DIRECTORY, f"{DIRECTORY}/workload-identity/gw-abc123"):
            assert _allows(role, "bedrock-agentcore:GetResourceApiKey", arn), arn
        assert _allows(role, "bedrock-agentcore:GetWorkloadAccessToken", "anything")


def test_nothing_in_the_stack_grants_the_whole_vault(named: dict):
    for statement in _statements(named):
        actions, resources = _actions(statement), _resources(statement)
        if actions & CREDENTIAL_ACTIONS:
            assert "*" not in resources, statement
            assert all(":token-vault/default" in r or ":workload-identity-directory/default" in r
                       for r in resources), statement
        if any(a.startswith("secretsmanager:") for a in actions):
            for resource in resources:
                if "bedrock-agentcore-identity" in resource:
                    assert "bedrock-agentcore-identity!default/" in resource, statement
                    assert not resource.endswith("!*"), statement


@pytest.mark.parametrize("env_name", ["", "default"])
def test_without_an_environment_name_there_are_no_roles_at_all(env_name: str):
    """No unsuffixed stack is ever synthesized (`stacks/naming.py`), so there is no role
    that could be handed a credential grant — the name functions' empty form above is
    never reached from a stack. (The frozen named environment is refused one level up,
    by the app's gate: tests/test_app_guard.py.)"""
    with pytest.raises(ValueError, match="env_name"):
        _stack(env_name)
