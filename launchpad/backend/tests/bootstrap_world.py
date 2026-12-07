"""A hermetic hub bootstrap with fakes ONLY at the AWS client boundary.

`run()` drives the real `app.services.bootstrap.run_bootstrap` — every stage is the real
function, the stack outputs come through the real `get_stack_outputs` from a fake
CloudFormation whose output KEYS are read from the CDK stack sources, and the config goes
through the real `write_config` (the suite's `isolated_config_file` points it at a temp file).

Why it exists: with hand-written dictionaries on each side of the bootstrap summary — its
consumer (`scripts/bootstrap.py`) and its producers (`run_gateway_bootstrap`, the stage
functions) — a key removed from a producer stays in the consumer's fixture, both sides are
green, and `make bootstrap` raises `KeyError` after every resource has been created. Tests
that need a bootstrap summary take it from here, so a producer change reaches every
consumer's test.
"""

import re
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

from app.services import aws_clients, gateway_bootstrap, memory_bootstrap, registry_console
from app.services import bootstrap as bs
from tests.test_memory_bootstrap import OUTPUTS as MEMORY_OUTPUTS
from tests.test_memory_bootstrap import SecOS

REPO_ROOT = Path(__file__).parents[2]
STACKS = REPO_ROOT / "infra" / "stacks"
ACCOUNT = "111111111111"
REGION = "cn-northwest-1"
GATEWAY_ID = "launchpad-gw-abc"
WORKER_ARN = f"arn:aws-cn:bedrock-agentcore:{REGION}:{ACCOUNT}:runtime/w-1"


@pytest.fixture
def host_environment(monkeypatch):
    """What `/etc/launchpad/env` gives every process on a host: the environment name and the
    environment's own domain. Set through the process environment, not on the cached
    `Settings` object — the bootstrap rebuilds its settings mid-run (the ledger migration)."""
    from app.core.config import get_settings

    monkeypatch.setenv("LAUNCHPAD_ENV_NAME", "t1")
    monkeypatch.setenv("LAUNCHPAD_MEMORY_DOMAIN_MODE", "dedicated")
    get_settings.cache_clear()
    yield
    monkeypatch.delenv("LAUNCHPAD_ENV_NAME")
    monkeypatch.delenv("LAUNCHPAD_MEMORY_DOMAIN_MODE")
    get_settings.cache_clear()


def declared_outputs(stack_file: str) -> list[str]:
    """The `CfnOutput` ids of one CDK stack source, in order — both the literal form
    `CfnOutput(self, "<Name>", …)` and the memory stacks' loop
    `for output_name, value in (("<Name>", …), …): CfnOutput(self, output_name, …)`."""
    text = (STACKS / stack_file).read_text(encoding="utf-8")
    names = re.findall(r'CfnOutput\(\s*self,\s*"(\w+)"', text)
    for loop in re.findall(
        r"for output_name, value in \((.*?)\):\s*CfnOutput\(self, output_name", text, re.S
    ):
        names += re.findall(r'\(\s*"(\w+)",', loop)
    assert names, f"no CfnOutput found in {stack_file}"
    return names


def base_stack_outputs() -> dict[str, str]:
    """One value per output the base stack really declares — never a hand-kept key list."""
    values = {
        "GatewayRoleArn": f"arn:aws-cn:iam::{ACCOUNT}:role/launchpad-gateway-role-{REGION}-t1",
        "AgentExecutionRoleArn": f"arn:aws-cn:iam::{ACCOUNT}:role/launchpad-exec-{REGION}-t1",
        "CodeBuildRoleArn": f"arn:aws-cn:iam::{ACCOUNT}:role/launchpad-codebuild-{REGION}-t1",
        "ArtifactsBucketName": f"launchpad-artifacts-{ACCOUNT}-{REGION}-t1",
        "EcrRepoName": "launchpad-agents-t1",
        "EcrRepoUri": f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com.cn/launchpad-agents-t1",
        "CodeBuildProjectName": "launchpad-agent-builder-t1",
    }
    names = declared_outputs("base_stack.py")
    assert set(names) == set(values), (
        "infra/stacks/base_stack.py declares outputs this world has no value for (or the "
        f"reverse): {sorted(set(names) ^ set(values))}"
    )
    return {name: values[name] for name in names}


def memory_stack_outputs() -> dict[str, str]:
    names = declared_outputs("memory_stack.py")
    assert set(names) == set(MEMORY_OUTPUTS), sorted(set(names) ^ set(MEMORY_OUTPUTS))
    return {name: MEMORY_OUTPUTS[name] for name in names}


def memory_domain_stack_outputs() -> dict[str, str]:
    return {name: MEMORY_OUTPUTS[name] for name in declared_outputs("memory_domain_stack.py")}


class FakeCloudFormation:
    """`describe_stacks` in CloudFormation's own shape, for this environment's stacks only."""

    def __init__(self, *, memory_stack: bool = True):
        self.stacks = {bs.base_stack_name(): base_stack_outputs()}
        if memory_stack:
            self.stacks[memory_bootstrap.memory_domain_stack_name()] = (
                memory_domain_stack_outputs())
            self.stacks[memory_bootstrap.memory_stack_name()] = memory_stack_outputs()
        self.described: list[str] = []

    def describe_stacks(self, StackName):  # noqa: N803
        self.described.append(StackName)
        if StackName not in self.stacks:
            raise ClientError({"Error": {"Code": "ValidationError",
                                         "Message": f"Stack {StackName} does not exist"}},
                              "DescribeStacks")
        return {"Stacks": [{"StackName": StackName, "Outputs": [
            {"OutputKey": k, "OutputValue": v} for k, v in self.stacks[StackName].items()]}]}


class FakeControl:
    """The `bedrock-agentcore-control` calls the hub bootstrap issues, with state, so a
    second run finds what the first created. Any other call is an AttributeError naming it
    — never a MagicMock that answers anything."""

    def __init__(self):
        self.providers: dict[str, dict] = {}
        self.gateways: dict[str, dict] = {}
        self.targets: dict[str, dict[str, dict]] = {}
        self.calls: list[str] = []

    # ── Identity: the model credential ──
    def _provider(self, name: str) -> dict:
        vault = f"arn:aws-cn:bedrock-agentcore:{REGION}:{ACCOUNT}:token-vault/default"
        return {"name": name,
                "credentialProviderArn": f"{vault}/apikeycredentialprovider/{name}",
                "apiKeySecretArn": (f"arn:aws-cn:secretsmanager:{REGION}:{ACCOUNT}:secret:"
                                    f"bedrock-agentcore-identity!default/apikey/{name}-x")}

    def get_api_key_credential_provider(self, name):
        self.calls.append("get_api_key_credential_provider")
        if name not in self.providers:
            raise ClientError({"Error": {"Code": "ResourceNotFoundException"}},
                              "GetApiKeyCredentialProvider")
        return self.providers[name]

    def create_api_key_credential_provider(self, name, apiKey):  # noqa: N803
        self.calls.append("create_api_key_credential_provider")
        self.providers[name] = self._provider(name)
        return self.providers[name]

    def update_api_key_credential_provider(self, name, apiKey):  # noqa: N803
        self.calls.append("update_api_key_credential_provider")
        return self.providers[name]

    # ── Gateway ──
    def list_gateways(self, **_kwargs):
        self.calls.append("list_gateways")
        return {"items": [{"gatewayId": g["gatewayId"], "name": g["name"]}
                          for g in self.gateways.values()]}

    def create_gateway(self, **kwargs):
        self.calls.append("create_gateway")
        self.gateways[GATEWAY_ID] = {
            "gatewayId": GATEWAY_ID, "name": kwargs["name"], "status": "READY",
            "gatewayArn": f"arn:aws-cn:bedrock-agentcore:{REGION}:{ACCOUNT}:gateway/{GATEWAY_ID}",
            "gatewayUrl": f"https://{GATEWAY_ID}.gateway.example/mcp",
            "roleArn": kwargs["roleArn"], "authorizerType": kwargs["authorizerType"],
        }
        self.targets[GATEWAY_ID] = {}
        return {"gatewayId": GATEWAY_ID}

    def get_gateway(self, gatewayIdentifier):  # noqa: N803
        return self.gateways[gatewayIdentifier]

    def list_gateway_targets(self, gatewayIdentifier, **_kwargs):  # noqa: N803
        self.calls.append("list_gateway_targets")
        return {"items": [{"targetId": t["targetId"], "name": t["name"]}
                          for t in self.targets[gatewayIdentifier].values()]}

    def create_gateway_target(self, gatewayIdentifier, name, **kwargs):  # noqa: N803
        self.calls.append("create_gateway_target")
        target_id = f"T{len(self.targets[gatewayIdentifier]) + 1}"
        self.targets[gatewayIdentifier][target_id] = {
            "targetId": target_id, "name": name, "status": "READY", **kwargs}
        return {"targetId": target_id}


def real_gateway_summary(control: "FakeControl | None" = None) -> dict[str, Any]:
    """What the gateway stage REALLY returns (`run_gateway_bootstrap` over a fake control
    plane) — for a test that replaces the stage but must hand its caller the true shape."""
    outputs = base_stack_outputs()
    return gateway_bootstrap.run_gateway_bootstrap(
        control or FakeControl(),
        {"region": REGION, "resources": {"gateway_role_arn": outputs["GatewayRoleArn"]}})


def _fake_eval_deployer():
    """The deploy job of the evaluation worker preset, settled in the ledger (the same stand-in
    `TestEnsureEvalWorker` uses): everything before and after it is the real stage."""
    from app.core.db import SessionLocal
    from app.models.ledger import Agent, Deployment, Job

    def run_job(job_id: str) -> None:
        with SessionLocal() as db:
            job = db.get(Job, job_id)
            agent = db.get(Agent, job.payload["agent_id"])
            agent.status, agent.arn, agent.resource_id = "active", WORKER_ARN, "w-1"
            deployment = db.get(Deployment, job.payload["deployment_id"])
            deployment.status = job.status = "succeeded"
            db.commit()

    return run_job


class World:
    """The fakes one hub bootstrap talks to. `install(monkeypatch)` wires them in;
    `bs.run_bootstrap(REGION)` (or the script's `main()`) then runs for real."""

    def __init__(self, *, memory_stack: bool = True):
        self.control = FakeControl()
        self.cloudformation = FakeCloudFormation(memory_stack=memory_stack)
        self.sts = MagicMock()
        self.sts.get_caller_identity.return_value = {
            "Account": ACCOUNT, "Arn": f"arn:aws-cn:sts::{ACCOUNT}:assumed-role/ops/i-0"}
        self.xray = MagicMock()
        self.xray.get_trace_segment_destination.return_value = {
            "Destination": "CloudWatchLogs", "Status": "ACTIVE"}
        self.logs = MagicMock()
        self.logs.describe_resource_policies.return_value = {
            "resourcePolicies": [{"policyName": "TransactionSearchXRayAccess"}]}
        self.logs.describe_log_groups.return_value = {"logGroups": []}
        self.ssm = MagicMock()
        self.opensearch = SecOS()
        self.requested: list[str] = []

    def client(self, service: str, _region: str) -> Any:
        self.requested.append(service)
        clients = {"bedrock-agentcore-control": self.control, "sts": self.sts,
                   "cloudformation": self.cloudformation, "xray": self.xray,
                   "logs": self.logs, "ssm": self.ssm}
        if service not in clients:
            raise AssertionError(f"the hub bootstrap asked for an unexpected client: {service}")
        return clients[service]

    def install(self, monkeypatch) -> "World":
        monkeypatch.setenv("LAUNCHPAD_MODELGW_API_KEY", "global-bedrock-key")
        monkeypatch.setattr(bs, "_client", self.client)
        monkeypatch.setattr(aws_clients, "opensearch_http",
                            lambda _ctx, _endpoint: self.opensearch)
        # the evaluation stage for real, with only the deploy job stood in
        real_eval = bs.ensure_eval_worker
        monkeypatch.setattr(
            bs, "ensure_eval_worker",
            lambda config, **kw: real_eval(config, run_job=_fake_eval_deployer(), **kw))
        # the registry step for real, with only the console import (MCP tools/list over
        # SigV4, S3 upload) stood in: one record per target the gateway really has
        monkeypatch.setattr(
            registry_console, "ensure_default_records",
            lambda _ws, log=None, auto_approve=False: [
                {"name": t["name"], "type": "MCP", "record_id": f"r-{t['targetId']}",
                 "created": True, "reconciled": False, "status": "APPROVED"}
                for targets in self.control.targets.values() for t in targets.values()])
        return self

    def run(self, monkeypatch) -> dict[str, Any]:
        self.install(monkeypatch)
        return bs.run_bootstrap(REGION, sleeper=lambda _s: None)
