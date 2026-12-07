"""Connections are told apart by environment, and environment-wide roles read only theirs.

The token vault and its Secrets Manager secrets are the account's; every Launchpad
environment there shares them. Three kinds of role are not scoped to one agent's exact
credentials — the gateway role, the shared execution role and the "my agent uses a gateway"
statement of a per-agent role — and a grant on the whole vault would let any of them read
another environment's credentials. What prevents that:

1. a Connection's provider name starts with the environment (`lpconn-<env>-…`,
   `core/connection_names.py`), applied when it is created;
2. a Connection is USED (a tool's auth, a gateway target) only when it is this
   environment's, checked before the vault is asked;
3. the three grants name this environment's credentials (`services/identity_scope.py`),
   evaluated here the way IAM does against the names other environments really use;
4. the CDK twin (`infra/stacks/credential_names.py`) says the same thing.

Tool auth must keep working: every test of a refusal has a twin that the environment's own
Connection is accepted or reachable.
"""

from __future__ import annotations

import fnmatch
import importlib.util
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app.core import connection_names, naming
from app.core import model_credential_names as names
from app.core.db import SessionLocal
from app.core.errors import AppError
from app.models.ledger import IdentityProvider
from app.schemas.agent import AgentSpec
from app.services import agent_iam, identity_scope, workspace_iam
from app.services import identity_gateway_targets as gateway_targets
from app.services import identity_providers as connections
from app.services.agent_iam import RoleContext
from tests import conftest

ACCOUNT, REGION = "111122223333", "cn-northwest-1"
AGENTCORE = f"arn:aws-cn:bedrock-agentcore:{REGION}:{ACCOUNT}"
SECRETSMANAGER = f"arn:aws-cn:secretsmanager:{REGION}:{ACCOUNT}"
VAULT = f"{AGENTCORE}:token-vault/default"
DIRECTORY = f"{AGENTCORE}:workload-identity-directory/default"
SECRETS = f"{SECRETSMANAGER}:secret:bedrock-agentcore-identity!default"
CTX = RoleContext(
    account_id=ACCOUNT, region=REGION, partition="aws-cn",
    artifacts_bucket="launchpad-artifacts-test",
    ecr_repo_arn=f"arn:aws-cn:ecr:{REGION}:{ACCOUNT}:repository/launchpad-agents",
)
CREDENTIAL_ACTIONS = set(identity_scope.CREDENTIAL_ACTIONS)


@pytest.fixture
def env(monkeypatch):
    """Run as the named environment `v3` (or another): `env()` / `env("p9")` / `env("")`."""
    monkeypatch.setattr(names, "credential_env", conftest.REAL_CREDENTIAL_ENV)

    def switch(value: str = "v3") -> None:
        monkeypatch.setattr(naming, "current_env_name", lambda: value)

    return switch


@pytest.fixture
def db():
    session = SessionLocal()
    yield session
    session.rollback()
    session.query(IdentityProvider).delete()
    session.commit()
    session.close()


def _vault(api=(), oauth=()) -> MagicMock:
    """A control plane whose vault holds the given providers (one page each)."""
    control = MagicMock()
    control.list_api_key_credential_providers.return_value = {
        "credentialProviders": [{"name": n, "credentialProviderArn": f"{VAULT}/a/{n}"}
                                for n in api]}
    control.list_oauth2_credential_providers.return_value = {
        "credentialProviders": [{"name": n, "credentialProviderArn": f"{VAULT}/o/{n}"}
                                for n in oauth]}
    control.create_api_key_credential_provider.side_effect = lambda **kw: {
        "name": kw["name"], "credentialProviderArn": f"{VAULT}/a/{kw['name']}"}
    control.create_oauth2_credential_provider.side_effect = lambda **kw: {
        "name": kw["name"], "credentialProviderArn": f"{VAULT}/o/{kw['name']}",
        "callbackUrl": "https://identity.example/callback"}
    control.list_gateway_targets.return_value = {"items": []}
    control.create_gateway_target.return_value = {"targetId": "T1", "status": "CREATING"}
    control.get_api_key_credential_provider.side_effect = lambda name: {
        "name": name, "credentialProviderArn": f"{VAULT}/apikeycredentialprovider/{name}"}
    control.get_oauth2_credential_provider.side_effect = lambda name: {
        "name": name, "credentialProviderArn": f"{VAULT}/oauth2credentialprovider/{name}"}
    return control


# ── 1. the name ──────────────────────────────────────────────────────────────────────
def test_a_connection_name_starts_with_the_environment(env):
    env("v3")
    assert connection_names.connection_prefix() == "lpconn-v3-"
    assert connection_names.connection_name("crm-key") == "lpconn-v3-crm-key"
    assert connection_names.connection_name("lpconn-v3-crm-key") == "lpconn-v3-crm-key"
    assert connection_names.connection_glob() == "lpconn-v3-*"
    assert connection_names.owns_connection("lpconn-v3-crm-key")
    # another environment's prefix is just part of a name here
    assert connection_names.connection_name("lpconn-p9-crm-key") == "lpconn-v3-lpconn-p9-crm-key"


@pytest.mark.parametrize("name", [
    "crm-key", "team-idp",                    # the unsuffixed environment's Connections
    "lpconn-p9-crm-key",                      # another named environment's
    "crm-v3-prod", "v2-crm-key", "lpconn-v3", "lpconn-v3-", "lpconn-v20-crm-key",
    "launchpad-modelgw-v3", "launchpad-litellm-v3",   # this environment's MODEL keys
    "launchpad-modelgw", "", None,
])
def test_only_prefixed_names_are_this_environments_connections(env, name):
    env("v3")
    assert not connection_names.owns_connection(name)


def test_two_environments_never_own_the_same_connection(env):
    typed = ["crm-key", "v3", "n1-x", "lpconn-n1-x", "lpconn-v3-x", "a_b", "v9-"]
    owned: dict[str, set[str]] = {}
    for env_name in ("v3", "n1", "v", "x2"):
        env(env_name)
        owned[env_name] = {connection_names.connection_name(n) for n in typed}
        assert all(connection_names.owns_connection(n) for n in owned[env_name])
    for one in owned:
        for other in owned:
            if one == other:
                continue
            env(other)
            assert not any(connection_names.owns_connection(n) for n in owned[one]), (one, other)


@pytest.mark.parametrize("unusable", ["", "default"])
def test_without_a_usable_environment_name_no_connection_is_named_or_owned(env, unusable):
    """Never an empty prefix, under which every provider in the vault would be "this
    environment's": an empty or frozen name is refused."""
    env(unusable)
    for call in (connection_names.connection_prefix, connection_names.connection_glob,
                 lambda: connection_names.connection_name("crm-key"),
                 lambda: connection_names.owns_connection("crm-key")):
        with pytest.raises(ValueError, match="env_name"):
            call()


def test_without_an_environment_name_the_environment_wide_grants_have_no_form(env):
    env("")
    with pytest.raises(names.EnvNameRequiredError):
        identity_scope.provider_arns(AGENTCORE, model_credentials=True)
    with pytest.raises(names.EnvNameRequiredError):
        identity_scope.secret_arns(SECRETSMANAGER, model_credentials=False)
    with pytest.raises(names.EnvNameRequiredError):
        workspace_iam.gateway_role_policy(ACCOUNT, REGION)


# ── creating a Connection ────────────────────────────────────────────────────────────
def test_a_new_api_key_connection_gets_the_environment_prefix(env, db):
    env("v3")
    control = _vault(api=["crm-key", "lpconn-p9-crm-key"])  # other environments' same name
    out = connections.create_api_key_connection(
        control, db, "default", name="crm-key", api_key="FAKE-member-key")
    assert out["name"] == "lpconn-v3-crm-key"
    control.create_api_key_credential_provider.assert_called_once_with(
        name="lpconn-v3-crm-key", apiKey="FAKE-member-key")
    [row] = db.query(IdentityProvider).all()
    assert row.name == "lpconn-v3-crm-key"
    # the same name again is a duplicate of THIS environment's Connection
    control.list_api_key_credential_providers.return_value = {
        "credentialProviders": [{"name": "lpconn-v3-crm-key"}]}
    with pytest.raises(AppError) as exc:
        connections.create_api_key_connection(
            control, db, "default", name="crm-key", api_key="FAKE-member-key")
    assert exc.value.code == "identity.connection_exists"


def test_a_new_oauth2_connection_gets_the_environment_prefix(env, db):
    env("v3")
    control = _vault()
    out = connections.create_oauth2_connection(
        control, db, "default", name="team-idp", vendor="CustomOauth2", client_id="cid",
        client_secret="FAKE-client-secret",
        discovery_url="https://idp.example/.well-known/openid-configuration")
    assert out["name"] == "lpconn-v3-team-idp"
    assert control.create_oauth2_credential_provider.call_args.kwargs["name"] == (
        "lpconn-v3-team-idp")


def test_a_name_too_long_with_the_prefix_is_refused_before_the_vault(env, db):
    env("v3")
    control = _vault()
    with pytest.raises(AppError) as exc:
        connections.create_api_key_connection(
            control, db, "default", name="k" * 120, api_key="FAKE-member-key")
    assert exc.value.status_code == 422 and exc.value.code == "identity.name_too_long"
    assert exc.value.detail == {"name": "k" * 120, "limit": 118}
    assert control.mock_calls == []
    out = connections.create_api_key_connection(
        control, db, "default", name="k" * 118, api_key="FAKE-member-key")
    assert len(out["name"]) == 128


# ── 2. using a Connection ────────────────────────────────────────────────────────────
def _spec_with(connection: str, kind: str = "api_key") -> AgentSpec:
    auth = {"connection": connection, "kind": kind}
    if kind == "api_key":
        auth["api_key"] = {"in": "header", "name": "x-api-key"}
    return AgentSpec(name="auth-agent", method="zip_runtime", system_prompt="p", tools=[
        {"type": "rest", "name": "facts", "config": {"url": "https://facts.example"},
         "auth": auth}])


FOREIGN_CONNECTIONS = ["team-key", "lpconn-p9-team-key", "launchpad-modelgw",
                       "launchpad-modelgw-v3", "launchpad-litellm-v3", "crm-v3-prod"]


@pytest.mark.parametrize("name", FOREIGN_CONNECTIONS)
def test_a_tool_cannot_use_a_credential_that_is_not_this_environments_connection(env, name):
    """The vault lists it — another environment put it there, or it is a model key — and a
    per-agent role would be granted exactly the provider the spec names."""
    env("v3")
    control = _vault(api=[*FOREIGN_CONNECTIONS, "lpconn-v3-team-key"])
    with pytest.raises(AppError) as exc:
        connections.validate_tool_auth(control, _spec_with(name))
    assert exc.value.status_code == 422
    assert exc.value.code == "identity.connection_not_in_environment"
    assert exc.value.detail == {"connection": name, "expected": "lpconn-v3-*"}
    assert control.mock_calls == []  # refused before the vault is asked


def test_a_tool_uses_this_environments_connection(env):
    env("v3")
    control = _vault(api=[*FOREIGN_CONNECTIONS, "lpconn-v3-team-key"])
    connections.validate_tool_auth(control, _spec_with("lpconn-v3-team-key"))  # no raise
    # … and still fails loudly when the vault does not have it
    with pytest.raises(AppError) as exc:
        connections.validate_tool_auth(control, _spec_with("lpconn-v3-gone"))
    assert exc.value.code == "identity.connection_unknown"


OPENAPI = json.dumps({"openapi": "3.0.0", "info": {"title": "t", "version": "1"},
                      "servers": [{"url": "https://api.example"}], "paths": {}})
RESOURCES = {"gateway_id": "gw-1"}


def _create_target(control, connection: str, kind: str = "api_key"):
    return gateway_targets.create_target(
        control, RESOURCES, name="facts-api", description=None, source="openapi",
        openapi_schema=OPENAPI, mcp_endpoint=None, connection=connection, kind=kind,
        mode="as_agent", scopes=["facts/read"] if kind == "oauth2" else [])


@pytest.mark.parametrize("name", FOREIGN_CONNECTIONS)
def test_a_gateway_target_cannot_bind_a_credential_of_another_environment(env, name):
    """The gateway role reads whatever a target is bound to. Binding the model key would
    send it to the target's endpoint; binding another environment's Connection would use
    their credential."""
    env("v3")
    control = _vault(api=FOREIGN_CONNECTIONS)
    with pytest.raises(AppError) as exc:
        _create_target(control, name)
    assert exc.value.code == "identity.connection_not_in_environment"
    control.create_gateway_target.assert_not_called()
    control.get_api_key_credential_provider.assert_not_called()


def test_a_gateway_target_binds_this_environments_connection(env):
    env("v3")
    control = _vault(api=["lpconn-v3-team-key"])
    _create_target(control, "lpconn-v3-team-key")
    sent = control.create_gateway_target.call_args.kwargs["credentialProviderConfigurations"]
    assert sent[0]["credentialProvider"]["apiKeyCredentialProvider"]["providerArn"].endswith(
        "/apikeycredentialprovider/lpconn-v3-team-key")


def test_the_connections_page_lists_this_environment_only(env, db):
    env("v3")
    control = _vault(
        api=["team-key", "lpconn-p9-team-key", "launchpad-modelgw",
             "launchpad-litellm-p9", "lpconn-v3-team-key", "launchpad-modelgw-v3"],
        oauth=["team-idp", "lpconn-v3-team-idp"])
    listed = {(c["kind"], c["name"]) for c in connections.list_connections(control, db, "default")}
    assert listed == {
        ("api_key", "lpconn-v3-team-key"), ("api_key", "launchpad-modelgw-v3"),
        ("oauth2", "lpconn-v3-team-idp"),
    }


# ── 3. the grants, evaluated the way IAM does ────────────────────────────────────────
OTHERS_PROVIDERS = [
    "apikeycredentialprovider/launchpad-modelgw",
    "apikeycredentialprovider/launchpad-litellm",
    "apikeycredentialprovider/launchpad-litellm-p9",
    "apikeycredentialprovider/lpconn-p9-crm-key",
    "apikeycredentialprovider/team-key",
    "apikeycredentialprovider/crm-v3-prod",
    "oauth2credentialprovider/team-idp",
    "oauth2credentialprovider/lpconn-p9-team-idp",
]
OTHERS_SECRETS = [
    "apikey/launchpad-modelgw-AbCdEf", "apikey/launchpad-litellm-AbCdEf",
    "apikey/launchpad-litellm-p9-AbCdEf", "apikey/lpconn-p9-crm-key-AbCdEf",
    "apikey/team-key-AbCdEf", "apikey/crm-v3-prod-AbCdEf", "oauth2/team-idp-AbCdEf",
    "oauth2/lpconn-p9-team-idp-AbCdEf",
]
OWN_MODEL = [
    ("apikeycredentialprovider/launchpad-modelgw-v3",
     "apikey/launchpad-modelgw-v3-AbCdEf"),
    ("apikeycredentialprovider/launchpad-litellm-v3", "apikey/launchpad-litellm-v3-AbCdEf"),
]
OWN_CONNECTIONS = [
    ("apikeycredentialprovider/lpconn-v3-crm-key", "apikey/lpconn-v3-crm-key-AbCdEf"),
    ("oauth2credentialprovider/lpconn-v3-team-idp", "oauth2/lpconn-v3-team-idp-AbCdEf"),
]


def _actions(statement: dict) -> set[str]:
    actions = statement["Action"]
    return set(actions if isinstance(actions, list) else [actions])


def _resources(statement: dict) -> list[str]:
    raw = statement["Resource"]
    return list(raw if isinstance(raw, list) else [raw])


def _allows(statements: list[dict], action: str, arn: str) -> bool:
    return any(
        s["Effect"] == "Allow"
        and any(fnmatch.fnmatchcase(action, a) for a in _actions(s))
        and any(fnmatch.fnmatchcase(arn, r) for r in _resources(s))
        for s in statements
    )


def _fetch_action(provider_tail: str) -> str:
    return ("bedrock-agentcore:GetResourceOauth2Token" if provider_tail.startswith("oauth2")
            else "bedrock-agentcore:GetResourceApiKey")


def _roles() -> dict[str, list[dict]]:
    """The three grants that are wider than one agent's exact credentials."""
    gateway_agent = AgentSpec(name="gw-agent", method="zip_runtime", system_prompt="p",
                              tools=[{"type": "gateway", "name": "hr_lookup"}])
    return {
        "shared execution role": workspace_iam.execution_role_policy(
            ACCOUNT, REGION, "launchpad-artifacts-test", CTX.ecr_repo_arn)["Statement"],
        "gateway role": workspace_iam.gateway_role_policy(ACCOUNT, REGION)["Statement"],
        "per-agent role of a gateway-using agent":
            agent_iam.policy_document(gateway_agent, CTX)["Statement"],
    }


@pytest.mark.parametrize("role", ["shared execution role", "gateway role",
                                  "per-agent role of a gateway-using agent"])
def test_no_environment_wide_grant_reaches_another_environments_credentials(env, role):
    env("v3")
    statements = _roles()[role]
    for tail in OTHERS_PROVIDERS:
        assert not _allows(statements, _fetch_action(tail), f"{VAULT}/{tail}"), (role, tail)
    for tail in OTHERS_SECRETS:
        assert not _allows(statements, "secretsmanager:GetSecretValue", f"{SECRETS}/{tail}"), (
            role, tail)
    # and nothing is granted on the whole vault
    for statement in statements:
        if _actions(statement) & CREDENTIAL_ACTIONS:
            assert "*" not in _resources(statement), (role, statement)
        if "secretsmanager:GetSecretValue" in _actions(statement):
            assert not any(r.endswith("identity!*") for r in _resources(statement)), role


def test_each_grant_still_reaches_what_tool_auth_and_models_need(env):
    env("v3")
    roles = _roles()
    for role, statements in roles.items():
        for provider, secret in OWN_CONNECTIONS:
            assert _allows(statements, _fetch_action(provider), f"{VAULT}/{provider}"), role
            assert _allows(statements, "secretsmanager:GetSecretValue", f"{SECRETS}/{secret}"), role
        # what the service authorises alongside the provider
        for arn in (VAULT, DIRECTORY):
            assert _allows(statements, "bedrock-agentcore:GetResourceApiKey", arn), (role, arn)
        assert _allows(statements, "bedrock-agentcore:GetWorkloadAccessToken", DIRECTORY), role
    for provider, secret in OWN_MODEL:
        # the model key: the shared role and every agent (its own model statements) — never
        # the gateway, whose targets are other people's endpoints
        for role in ("shared execution role", "per-agent role of a gateway-using agent"):
            assert _allows(roles[role], "bedrock-agentcore:GetResourceApiKey",
                           f"{VAULT}/{provider}"), role
            assert _allows(roles[role], "secretsmanager:GetSecretValue",
                           f"{SECRETS}/{secret}"), role
        assert not _allows(roles["gateway role"], "bedrock-agentcore:GetResourceApiKey",
                           f"{VAULT}/{provider}")
        assert not _allows(roles["gateway role"], "secretsmanager:GetSecretValue",
                           f"{SECRETS}/{secret}")


def test_the_gateway_statement_of_a_per_agent_role_is_scoped_to_the_agents_own_identity(env):
    env("v3")
    spec = AgentSpec(name="gw-agent", method="zip_runtime", system_prompt="p",
                     tools=[{"type": "gateway", "name": "hr_lookup"}])
    by_sid = {s["Sid"]: s for s in agent_iam.policy_document(spec, CTX)["Statement"]}
    assert not (_actions(by_sid["AgentCoreWorkloadIdentity"]) & CREDENTIAL_ACTIONS)
    fetch = by_sid["GatewayConnectionCredentials"]
    assert _actions(fetch) == CREDENTIAL_ACTIONS
    assert _resources(fetch) == [
        VAULT, DIRECTORY, agent_iam.own_workload_identity_arn(spec, CTX),
        f"{VAULT}/apikeycredentialprovider/lpconn-v3-*",
        f"{VAULT}/oauth2credentialprovider/lpconn-v3-*",
    ]
    assert _resources(by_sid["IdentityVaultSecrets"]) == [
        f"{SECRETS}/apikey/lpconn-v3-*-*", f"{SECRETS}/oauth2/lpconn-v3-*-*"]


# ── 4. the CDK twin ──────────────────────────────────────────────────────────────────
def _cdk_names():
    path = Path(__file__).resolve().parents[2] / "infra" / "stacks" / "credential_names.py"
    spec = importlib.util.spec_from_file_location("launchpad_cdk_credential_names", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("env_name", ["v3", "n1", "x7"])
def test_the_cdk_copy_names_the_same_credentials(env, env_name):
    env(env_name)
    cdk = _cdk_names()
    assert cdk.CONNECTION_PREFIX == connection_names.CONNECTION_PREFIX
    assert cdk.connection_family(env_name) == connection_names.connection_glob()
    assert cdk.model_credential_family(env_name) == names.credential_provider_glob()
    identity = f"{DIRECTORY}/workload-identity/*"
    for model_credentials in (True, False):
        assert cdk.provider_arns(AGENTCORE, env_name, model_credentials=model_credentials) == (
            identity_scope.provider_arns(AGENTCORE, model_credentials=model_credentials))
        assert cdk.secret_arns(SECRETSMANAGER, env_name, model_credentials=model_credentials) == (
            identity_scope.secret_arns(SECRETSMANAGER, model_credentials=model_credentials))
        assert cdk.token_resources(
            AGENTCORE, identity, env_name, model_credentials=model_credentials) == (
                identity_scope.token_resources(
                    AGENTCORE, identity, model_credentials=model_credentials))


def test_a_per_agent_role_is_never_granted_a_foreign_provider_named_in_a_spec(env):
    """Second lock behind `validate_tool_auth`: the exact-name tool-auth grants are built
    for this environment's Connections only."""
    env("v3")
    own = agent_iam.policy_document(_spec_with("lpconn-v3-team-key"), CTX)["Statement"]
    assert _allows(own, "bedrock-agentcore:GetResourceApiKey",
                   f"{VAULT}/apikeycredentialprovider/lpconn-v3-team-key")
    assert _allows(own, "secretsmanager:GetSecretValue",
                   f"{SECRETS}/apikey/lpconn-v3-team-key-AbCdEf")
    for name in ("team-key", "lpconn-p9-team-key", "launchpad-litellm"):
        foreign = agent_iam.policy_document(_spec_with(name), CTX)["Statement"]
        assert not _allows(foreign, "bedrock-agentcore:GetResourceApiKey",
                           f"{VAULT}/apikeycredentialprovider/{name}"), name
        assert not _allows(foreign, "secretsmanager:GetSecretValue",
                           f"{SECRETS}/apikey/{name}-AbCdEf"), name
        assert "ToolAuthApiKey" not in {s["Sid"] for s in foreign}
