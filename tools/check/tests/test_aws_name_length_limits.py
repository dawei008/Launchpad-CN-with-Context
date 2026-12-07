"""What the service refuses and no linter sees: a name that outgrows its limit when the deployment's names are long.

A bucket is named ``<prefix>-<env>-…-<account>-<region>``; with a four-letter prefix it has 46 characters,
with the longest prefix and environment name the tools take it has more than the 63 S3 accepts, and the
stack rolls back when it reaches that bucket. cfn-lint sees a ``Fn::Sub`` or a ``Fn::Join`` and cannot tell.

Here every name is read at its longest: the templates of the repository with each parameter at the longest
value its own rule lets through, the names the deploy tool derives, and the templates the two CDK apps
synthesize for the longest deployments the deploy tool takes (``templates_at_their_longest.py``). The limits
are the ones of each service's API reference; a property that carries a name and has no entry fails, so a
new kind of named resource gets a limit or a stated reason.
"""

from __future__ import annotations

import dataclasses
import re
import sys

import pytest
import templates_at_their_longest as longest
from templates_at_their_longest import REPO, Longest

#: (resource type, property) → the longest name the service accepts, in characters. The source is the
#: operation of the service's API reference that creates the resource, unless said otherwise.
LIMITS: dict[tuple[str, str], int] = {
    ("AWS::S3::Bucket", "BucketName"): 63,  # S3 User Guide, general purpose bucket naming rules
    ("AWS::IAM::Role", "RoleName"): 64,  # IAM CreateRole
    ("AWS::IAM::InstanceProfile", "InstanceProfileName"): 128,  # IAM CreateInstanceProfile
    ("AWS::IAM::ManagedPolicy", "ManagedPolicyName"): 128,  # IAM CreatePolicy
    ("AWS::IAM::Policy", "PolicyName"): 128,  # IAM PutRolePolicy
    ("AWS::IAM::Role", "Policies[].PolicyName"): 128,  # IAM PutRolePolicy
    ("AWS::Lambda::Function", "FunctionName"): 64,  # Lambda CreateFunction: the name alone, not the ARN
    ("AWS::BedrockAgentCore::Runtime", "AgentRuntimeName"): 48,  # AgentCore CreateAgentRuntime: [a-zA-Z][a-zA-Z0-9_]{0,47}
    ("AWS::OpenSearchService::Domain", "DomainName"): 28,  # OpenSearch Service CreateDomain
    ("AWS::ElasticLoadBalancingV2::LoadBalancer", "Name"): 32,  # ELB CreateLoadBalancer
    ("AWS::ElasticLoadBalancingV2::TargetGroup", "Name"): 32,  # ELB CreateTargetGroup
    ("AWS::Events::Rule", "Name"): 64,  # EventBridge PutRule
    ("AWS::Scheduler::ScheduleGroup", "Name"): 64,  # EventBridge Scheduler CreateScheduleGroup
    ("AWS::SQS::Queue", "QueueName"): 80,  # SQS CreateQueue
    ("AWS::StepFunctions::StateMachine", "StateMachineName"): 80,  # Step Functions CreateStateMachine
    ("AWS::Neptune::DBCluster", "DBClusterIdentifier"): 63,  # Neptune CreateDBCluster
    ("AWS::Neptune::DBInstance", "DBInstanceIdentifier"): 63,  # Neptune CreateDBInstance
    ("AWS::Neptune::DBSubnetGroup", "DBSubnetGroupName"): 255,  # Neptune CreateDBSubnetGroup
    ("AWS::RDS::DBInstance", "DBInstanceIdentifier"): 63,  # RDS CreateDBInstance
    ("AWS::RDS::DBSubnetGroup", "DBSubnetGroupName"): 255,  # RDS CreateDBSubnetGroup
    ("AWS::Athena::WorkGroup", "Name"): 128,  # Athena CreateWorkGroup
    ("AWS::WAFv2::WebACL", "VisibilityConfig.MetricName"): 128,  # WAF VisibilityConfig: "from one to 128 characters long"
    ("AWS::WAFv2::WebACL", "Rules[].VisibilityConfig.MetricName"): 128,
    ("AWS::CodeBuild::Project", "Name"): 150,  # CodeBuild CreateProject
    ("AWS::ServiceDiscovery::PrivateDnsNamespace", "Name"): 253,  # Cloud Map CreatePrivateDnsNamespace
    ("AWS::DynamoDB::Table", "TableName"): 255,  # DynamoDB Developer Guide, naming rules
    ("AWS::CloudWatch::Alarm", "AlarmName"): 255,  # CloudWatch PutMetricAlarm
    ("AWS::CloudWatch::Dashboard", "DashboardName"): 255,  # CloudWatch PutDashboard
    ("AWS::EC2::SecurityGroup", "GroupName"): 255,  # EC2 CreateSecurityGroup
    ("AWS::ECS::Cluster", "ClusterName"): 255,  # ECS CreateCluster
    ("AWS::ECS::Service", "ServiceName"): 255,  # ECS CreateService
    ("AWS::ECS::TaskDefinition", "Family"): 255,  # ECS RegisterTaskDefinition
    ("AWS::ECS::TaskDefinition", "ContainerDefinitions[].Name"): 255,  # ECS ContainerDefinition
    ("AWS::ECR::Repository", "RepositoryName"): 256,  # ECR CreateRepository
    ("AWS::KMS::Alias", "AliasName"): 256,  # KMS CreateAlias
    ("AWS::Logs::LogGroup", "LogGroupName"): 512,  # CloudWatch Logs CreateLogGroup
    ("AWS::SecretsManager::Secret", "Name"): 512,  # Secrets Manager CreateSecret
    ("AWS::SSM::Parameter", "Name"): 1011,  # Systems Manager PutParameter: 2048, of which 1037 are reserved
}
#: Top-level properties that look like a name and are not checked against a length, and why. A property
#: the templates decide (literal text, or text built from parameters) that is in neither table fails.
NOT_A_LIMITED_NAME: dict[tuple[str, str], str] = {
    ("AWS::ApiGateway::RestApi", "Name"): "the API reference (CreateRestApi, name) states no length",
    ("AWS::ApiGateway::Stage", "StageName"): "a fixed word of the template, the same for every deployment",
    ("AWS::CloudWatch::Alarm", "MetricName"): "the metric the alarm watches, not a name the stack creates",
    ("AWS::EC2::VPCEndpoint", "ServiceName"): "the service's own endpoint name",
    ("AWS::Lambda::Permission", "FunctionName"): "the function of another resource",
    ("AWS::Logs::MetricFilter", "LogGroupName"): "the log group of another resource",
    ("AWS::Neptune::DBCluster", "DBSubnetGroupName"): "the subnet group of another resource, checked there",
    ("AWS::Neptune::DBInstance", "DBClusterIdentifier"): "the cluster of another resource, checked there",
    ("AWS::RDS::DBInstance", "DBName"): "a fixed word of the template, the same for every deployment",
    ("AWS::ServiceDiscovery::Service", "Name"): "a fixed word of the template, the same for every deployment",
}
_LOOKS_LIKE_A_NAME = re.compile(r"(Name|Identifier)$|^Family$")
#: Resource types whose properties are an agreement with a function of the stack, not with an AWS API.
_CUSTOM = re.compile(r"^(Custom::|AWS::CloudFormation::CustomResource$)")


def problems(template: dict, *, region: str = max(longest.REGIONS, key=len)) -> list[str]:
    """Every name of ``template`` that is longer than its service accepts, read at its longest; and every
    property that carries a name the template decides and has no limit recorded."""
    reading = Longest(template, region=region)
    found = []
    for logical, resource in reading.resources.items():
        kind, properties = resource.get("Type", ""), resource.get("Properties") or {}
        if _CUSTOM.match(kind):
            continue
        for (limited, path), limit in LIMITS.items():
            if limited != kind:
                continue
            for where, value in longest.values_at(properties, path):
                text = reading.text(value)
                if text is not None and len(text) > limit:
                    found.append(f"{logical}.{where}: {len(text)} characters at its longest, {kind} takes {limit}: {text}")
        for name, value in properties.items():
            if _LOOKS_LIKE_A_NAME.search(name) and (kind, name) not in LIMITS and (kind, name) not in NOT_A_LIMITED_NAME:
                if reading.text(value) is not None:
                    found.append(f"{logical}.{name}: no limit is recorded for {kind} {name}; add it to LIMITS, or to NOT_A_LIMITED_NAME with the reason")
    return found


def count(template: dict) -> int:
    """How many names of ``template`` are held against a limit."""
    reading = Longest(template)
    return sum(
        reading.text(value) is not None
        for resource in reading.resources.values()
        for (kind, path) in LIMITS
        if kind == resource.get("Type")
        for _, value in longest.values_at(resource.get("Properties") or {}, path)
    )


# ---- the check itself ---------------------------------------------------------------------------------------


def test_the_check_sees_a_name_that_outgrows_its_limit() -> None:
    template = longest.parse(
        """
Parameters:
  EnvName: {Type: String, AllowedPattern: "^[a-z][a-z0-9]{0,11}$"}
  Short: {Type: String, AllowedPattern: "^[a-z]{1,3}$"}
  Size: {Type: String, AllowedValues: [small, extra-large]}
  Anything: {Type: String}
Conditions:
  Named: !Not [!Equals [!Ref Short, ""]]
Resources:
  Fits:
    Type: AWS::S3::Bucket
    Properties: {BucketName: !Sub "lpcoa-${EnvName}-artifacts-${AWS::AccountId}-${AWS::Region}"}
  TooLong:
    Type: AWS::S3::Bucket
    Properties: {BucketName: !Sub "lpcoa-${EnvName}-release-artifacts-${AWS::AccountId}-${AWS::Region}"}
  Joined:
    Type: AWS::ElasticLoadBalancingV2::LoadBalancer
    Properties: {Name: !Join ["-", [frontend, !Ref EnvName, !Ref Size]]}
  Either:
    Type: AWS::IAM::Role
    Properties:
      RoleName: !Sub ["host-${AWS::Region}${Suffix}-the-instance-role-of-the-console-host-x-x", {Suffix: !If [Named, !Sub "-${Short}", ""]}]
      Policies: [{PolicyName: !Sub "${AWS::StackName}-inline", PolicyDocument: {}}]
  AtTheLimit:
    Type: AWS::Lambda::Function
    Properties: {FunctionName: !Sub "${EnvName}-a-function-whose-name-is-at-the-limit-of-lambda-012"}
  Generated:
    Type: AWS::S3::Bucket
  GivenWhole:
    Type: AWS::S3::Bucket
    Properties: {BucketName: !Ref Anything}
  Unknown:
    Type: AWS::Made::Up
    Properties: {ThingName: !Sub "thing-${EnvName}", OtherName: !Ref Anything}
  OfAFunction:
    Type: Custom::Made
    Properties: {ThingName: !Sub "thing-${EnvName}"}
"""
    )
    assert problems(template) == [
        "TooLong.BucketName: 64 characters at its longest, AWS::S3::Bucket takes 63: lpcoa-xxxxxxxxxxxx-release-artifacts-111111111111-cn-northwest-1",
        "Joined.Name: 33 characters at its longest, AWS::ElasticLoadBalancingV2::LoadBalancer takes 32: frontend-xxxxxxxxxxxx-extra-large",
        "Either.RoleName: 65 characters at its longest, AWS::IAM::Role takes 64: host-cn-northwest-1-xxx-the-instance-role-of-the-console-host-x-x",
        f"Either.Policies[0].PolicyName: 135 characters at its longest, AWS::IAM::Role takes 128: {'s' * 128}-inline",
        "Unknown.ThingName: no limit is recorded for AWS::Made::Up ThingName; add it to LIMITS, or to NOT_A_LIMITED_NAME with the reason",
    ]
    # the shorter region leaves the bucket's and the role's names room
    assert [line.split(":")[0] for line in problems(template, region="cn-north-1")] == ["Joined.Name", "Either.Policies[0].PolicyName", "Unknown.ThingName"]
    assert count(template) == 6


def test_the_length_of_a_pattern_is_read_from_the_pattern() -> None:
    assert [longest.width(pattern) for pattern in ("^[a-z][a-z0-9]{0,11}$", "[a-z]{2}|[a-z]{5}", "^$|^x{3}$", "^[a-z]+$", ".*")] == [12, 5, 3, None, None]
    assert longest.longest_parameter({"Type": "String", "AllowedPattern": "^[a-z]+$", "MaxLength": 96}) == 96
    assert longest.longest_parameter({"Type": "String", "Default": "anything"}) is None


# ---- the templates of the repository ------------------------------------------------------------------------


@pytest.mark.parametrize("path", longest.templates(), ids=lambda path: path.relative_to(REPO).as_posix())
def test_every_name_in_a_template_fits_at_its_longest(path) -> None:
    assert problems(longest.load(path)) == []


def test_the_templates_name_what_this_reads() -> None:
    """The count moves when a template gains or loses a name; it is here so that a reader that silently
    stops finding names fails."""
    assert sum(count(longest.load(path)) for path in longest.templates()) == 32


# ---- the names the deploy tool takes and derives -------------------------------------------------------------


def test_the_longest_names_the_deploy_tool_takes() -> None:
    """The longest prefix and environment name depend on each other and on the region: together with the
    account id and the region they make the longest bucket name of the data service."""
    assert [deployment.id for deployment in longest.deployments()] == [
        "cn-north-1/prefix15/env12/console3/identity11",
        "cn-north-1/prefix16/env11/console3/identity11",
        "cn-northwest-1/prefix11/env12/console3/identity15",
        "cn-northwest-1/prefix16/env7/console3/identity15",
    ]


@pytest.mark.parametrize("deployment", longest.deployments(), ids=lambda deployment: deployment.id)
def test_one_character_more_is_refused_before_anything_is_created(deployment: longest.Deployment) -> None:
    longer = {
        "prefix": longest.name_of(len(deployment.prefix) + 1, "p"), "env": longest.name_of(len(deployment.env) + 1, "e"),
        "console": longest.name_of(len(deployment.console) + 1, "c"), "identity": longest.name_of(len(deployment.identity) + 1, "i"),
    }  # fmt: skip
    assert longest.refusals(deployment) == []
    for field, value in longer.items():
        assert longest.refusals(dataclasses.replace(deployment, **{field: value})) != [], field


def _derived(deployment: longest.Deployment) -> list[tuple[str, str, int]]:
    """(what, name, limit) for the names the deploy tool derives from a deployment's names."""
    sys.path.insert(0, str(REPO / "integration" / "deploy"))
    try:
        from lpcoa_preflight import guard
    finally:
        sys.path.pop(0)
    values = longest.seed(deployment)
    names = guard.Names(values)
    role = guard._ROLE_ARN.fullmatch(values["LPCOA_GATEWAY_ROLE_ARN"])["name"]  # noqa: SLF001 - the tool's own reading of the ARN
    stacks = [names.addresses_stack, names.buildhost_stack, names.vpc_stack, *names.launchpad_stacks, names.coa_stack("metric-service")]
    return [
        *((f"stack {stack}", stack, longest.STACK_NAME_LIMIT) for stack in stacks),
        ("the build host's artifact bucket", names.artifact_bucket(longest.ACCOUNT), 63),
        ("the console's release bucket", values["LPCOA_LAUNCHPAD_RELEASE_BUCKET"], 63),
        ("the gateway's role", role, 64),
        ("the identity directory function", values["LPCOA_IDP_DIRECTORY_FUNCTION"], 64),
        ("the service identity's runtime", values["LPCOA_SERVICE_RUNTIME_NAME"], 48),
        ("the gateway", values["LPCOA_GATEWAY_NAME"], 48),  # AgentCore CreateGateway: ([0-9a-zA-Z][-]?){1,48}
        ("the service identity's secret", names.service_secret, 512),
        ("the service identity's parameters", names.service_parameter_path, 1011),
        ("the console password parameter", values["LPCOA_CONSOLE_PASSWORD_PARAMETER"], 1011),
        ("the call-rate table", names.rate_table, 255),
    ]


@pytest.mark.parametrize("deployment", longest.deployments(), ids=lambda deployment: deployment.id)
def test_every_name_the_deploy_tool_derives_fits(deployment: longest.Deployment) -> None:
    derived = _derived(deployment)
    assert len(derived) == 20
    assert [f"{what}: {len(name)} characters, the limit is {limit}: {name}" for what, name, limit in derived if len(name) > limit] == []


@pytest.mark.parametrize("deployment", longest.deployments(), ids=lambda deployment: deployment.id)
def test_what_the_deploy_tool_hands_the_console_host_template_is_what_its_parameters_take(deployment: longest.Deployment) -> None:
    """A value outside a parameter's AllowedPattern or MaxLength is refused when the stack is created."""
    sys.path.insert(0, str(REPO / "integration" / "deploy"))
    try:
        from lpcoa_deploy import upinput
    finally:
        sys.path.pop(0)
    values = longest.seed(deployment) | {
        "LPCOA_CONSOLE_EIP_ALLOCATION_ID": "eipalloc-0123456789abcdef0", "LPCOA_CONSOLE_IP_ADDRESS": "203.0.113.20",
        "LPCOA_HOST_EIP_ALLOCATION_ID": "eipalloc-0123456789abcdef1", "SCL_LAUNCHPAD_HOST_ADDRESS": "203.0.113.21",
        "SCL_EXPECT_COMMIT": "0" * 40, "LPCOA_ENTRY_ORIGIN": "https://203.0.113.10:8443", "LPCOA_IDP_EGRESS_CIDR": "203.0.113.30/32",
        "SCL_VPC_ID": "vpc-0123456789abcdef0", "SCL_VPC_PUBLIC_SUBNET_IDS": "subnet-0123456789abcdef0,subnet-0123456789abcdef1",
        "SCL_VPC_PRIVATE_SUBNET_IDS": "subnet-0123456789abcdef2,subnet-0123456789abcdef3", "LPCOA_S3_PREFIX_LIST_ID": "pl-0123456789abcdef0",
    }  # fmt: skip
    settings = upinput.Settings(given={}, up={"UP_OPERATOR_CIDR": "203.0.113.7/32"})
    handed = upinput.launchpad_config(values, settings, account=longest.ACCOUNT, profile=None, engine="engine.tar.gz")["parameters"]
    declared = longest.load(REPO / "launchpad/infra/ec2/launchpad-cn-ec2.yaml")["Parameters"]
    refused = []
    for name, value in handed.items():
        rule = declared[name]
        if "AllowedPattern" in rule and not re.fullmatch(rule["AllowedPattern"], value):
            refused.append(f"{name}={value} is not {rule['AllowedPattern']}")
        if len(value) > int(rule.get("MaxLength", len(value))):
            refused.append(f"{name}={value} has {len(value)} characters, MaxLength is {rule['MaxLength']}")
    assert refused == []
    assert {"ConsoleTlsSecretName", "UnifiedSignInSecretName", "EntryCaCertificateParameter", "IdentityDirectoryFunctionName", "CodeBucket"} <= set(handed)


def test_the_stack_templates_take_the_longest_environment_name_and_prefix() -> None:
    """The build host's and the network's stacks get the data service's environment name (and prefix) as a
    parameter; the console's stacks get the console's."""
    by_length: dict[str, int] = {}
    for deployment in longest.deployments():
        for field in ("prefix", "env", "console"):
            by_length[field] = max(by_length.get(field, 0), len(getattr(deployment, field)))
    takes = {
        ("platform/buildhost/buildhost.yaml", "EnvName"): "env", ("platform/buildhost/buildhost.yaml", "CoaPrefix"): "prefix",
        ("platform/network/network.yaml", "EnvName"): "env", ("launchpad/infra/ec2/launchpad-cn-ec2.yaml", "EnvName"): "console",
        ("launchpad/infra/ec2/launchpad-host-state.yaml", "EnvName"): "console", ("launchpad/infra/ec2/launchpad-cdk-bootstrap.yaml", "EnvName"): "console",
    }  # fmt: skip
    for (template, parameter), field in takes.items():
        rule = longest.load(REPO / template)["Parameters"][parameter]
        assert (longest.longest_parameter(rule) or 0) >= by_length[field], (template, parameter)


# ---- the templates the CDK apps synthesize ------------------------------------------------------------------


def _synthesis_problems(templates: dict[str, dict], region: str) -> list[str]:
    found = [f"stack name {stack}: {len(stack)} characters, the limit is {longest.STACK_NAME_LIMIT}" for stack in templates if len(stack) > longest.STACK_NAME_LIMIT]
    for stack, template in templates.items():
        found += [f"{stack}: {problem}" for problem in problems(template, region=region)]
    return found


@pytest.mark.parametrize("deployment", longest.deployments(), ids=lambda deployment: deployment.id)
def test_every_name_the_data_service_app_synthesizes_fits(deployment: longest.Deployment) -> None:
    templates = longest.synthesized("coa", deployment)
    assert len(templates) >= 16 and sum(count(template) for template in templates.values()) >= 300
    assert all(stack.startswith(f"{deployment.prefix}-{deployment.env}-") for stack in templates)
    assert _synthesis_problems(templates, deployment.region) == []


@pytest.mark.parametrize("deployment", longest.deployments(), ids=lambda deployment: deployment.id)
def test_every_name_the_console_app_synthesizes_fits(deployment: longest.Deployment) -> None:
    templates = longest.synthesized("launchpad", deployment)
    assert len(templates) == 3 and sum(count(template) for template in templates.values()) >= 15
    assert all(stack.endswith(f"-{deployment.console}") for stack in templates)
    assert _synthesis_problems(templates, deployment.region) == []
