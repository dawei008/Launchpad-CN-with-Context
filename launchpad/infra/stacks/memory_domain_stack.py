"""LaunchpadMemoryDomainStack — one environment's own OpenSearch domain.

The domain (k-NN, fine-grained access control, encrypted, HTTPS-only), its FGAC master
role and its SSM discovery parameters all carry the environment name:
`launchpad-memory-domain-<env>`, `lp-memory-<region>-<env>`,
`launchpad-memory-admin-<region>-<env>`, `/launchpad/memory-domain/<region>/<env>/…`.
The unsuffixed names are the frozen default environment's and are never produced here.
The per-environment `launchpad-memory-<env>` stack (`memory_stack.py`) adds the queue,
extractor Lambda and IAM on top of it.

FGAC master: a stack-owned admin role (trust = this account). The environment's backend
assumes it for its OpenSearch calls (`memory_admin_role_arn` on the workspace context), and
the EC2 ops role is granted `sts:AssumeRole` on this one role, by name, for it (the trust
is the whole account's, so the grant must not be a prefix: it would reach every
environment's administrator).

How the memory stack finds the domain without a cross-stack export: the domain name and
the admin role name are deterministic, so their ARNs are computed from `(partition,
region, account, env)`; only the endpoint hostname (random suffix) is published — as this
stack's `MemoryDomainEndpoint` output *and* the SSM parameter
`/launchpad/memory-domain/<region>/<env>/endpoint`, which the memory stack resolves at
deploy time through an `AWS::SSM::Parameter::Value<String>` parameter.
"""

from aws_cdk import CfnOutput, RemovalPolicy, Stack
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_iam as iam
from aws_cdk import aws_opensearchservice as opensearch
from aws_cdk import aws_ssm as ssm
from constructs import Construct

from stacks.naming import env_name_from_context, suffixed, validate_env_name

# The BASE name: the stack is `launchpad-memory-domain-<env>` (mirrored by
# backend/app/services/memory_bootstrap.py::MEMORY_DOMAIN_STACK_NAME).
DOMAIN_STACK_NAME = "launchpad-memory-domain"
SSM_PREFIX = "/launchpad/memory-domain"

DEFAULT_INSTANCE_TYPE = "t3.small.search"
# UNVERIFIED in cn-northwest-1; context override via `opensearch_version`,
# documented fallback OpenSearch_2.17.
DEFAULT_VERSION = "OpenSearch_2.19"


def regional_domain_name(region: str, env_name: str) -> str:
    """OpenSearch domain names must be <= 28 chars, lowercase, start with a letter."""
    return suffixed(f"lp-memory-{region}", env_name)


def admin_role_name(region: str, env_name: str) -> str:
    return suffixed(f"launchpad-memory-admin-{region}", env_name)


def ssm_parameter_name(region: str, key: str, env_name: str) -> str:
    """`/launchpad/memory-domain/<region>/<env>/<key>` — `key` ∈ endpoint | arn |
    admin-role-arn."""
    return f"{SSM_PREFIX}/{region}/{validate_env_name(env_name)}/{key}"


class LaunchpadMemoryDomainStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)
        domain_env = env_name_from_context(self.node)

        def ctx(key, default):
            return self.node.try_get_context(key) or default

        # ---- FGAC master: the stack-owned admin role the environment's backend assumes ----
        # No principal is granted sts:AssumeRole on it *here* — the EC2 ops role's own
        # policy carries that grant (infra/ec2/launchpad-cn-ec2.yaml, Sid
        # MemoryAdminAssume); an off-host operator adds it to their identity.
        admin_role = iam.Role(
            self,
            "MemoryAdminRole",
            role_name=admin_role_name(self.region, domain_env),
            assumed_by=iam.AccountPrincipal(self.account),
            description=(
                "FGAC master of this environment's Launchpad memory domain; assumed by "
                "its hub for bootstrap/console access"
            ),
        )

        # ---- OpenSearch domain: one t3.small node, FGAC, encrypted, HTTPS-only ----
        domain = opensearch.Domain(
            self,
            "MemoryDomain",
            domain_name=regional_domain_name(self.region, domain_env),
            version=opensearch.EngineVersion.open_search(
                str(ctx("opensearch_version", DEFAULT_VERSION)).removeprefix("OpenSearch_")
            ),
            capacity=opensearch.CapacityConfig(
                data_nodes=1,
                data_node_instance_type=ctx("opensearch_instance_type", DEFAULT_INSTANCE_TYPE),
                multi_az_with_standby_enabled=False,
            ),
            ebs=opensearch.EbsOptions(volume_size=10, volume_type=ec2.EbsDeviceVolumeType.GP3),
            encryption_at_rest=opensearch.EncryptionAtRestOptions(enabled=True),
            node_to_node_encryption=True,
            enforce_https=True,
            fine_grained_access_control=opensearch.AdvancedSecurityOptions(
                master_user_arn=admin_role.role_arn
            ),
            # Deleting this stack is the last step of the environment's teardown
            # (scripts/teardown.py); the domain goes with it.
            removal_policy=RemovalPolicy.DESTROY,
        )
        # Access policy names the master and the account root only — never "*".
        # The per-environment principals (exec role, extractor, agent roles) are unknown
        # here and arrive later; the account-root entry delegates them to their own IAM
        # identity policies (`es:ESHttp*` on this domain, granted in memory_stack.py /
        # agent_iam.py), and FGAC then confines each to its environment's indices.
        domain.add_access_policies(
            iam.PolicyStatement(
                actions=["es:ESHttp*"],
                resources=[f"{domain.domain_arn}/*"],
                principals=[admin_role, iam.AccountRootPrincipal()],
            )
        )

        # ---- discovery for environments created later (no cross-stack export) ----
        ssm.StringParameter(
            self,
            "MemoryDomainEndpointParameter",
            parameter_name=ssm_parameter_name(self.region, "endpoint", domain_env),
            string_value=domain.domain_endpoint,
            description="Launchpad memory OpenSearch domain endpoint of this environment",
        )
        ssm.StringParameter(
            self,
            "MemoryDomainArnParameter",
            parameter_name=ssm_parameter_name(self.region, "arn", domain_env),
            string_value=domain.domain_arn,
            description="Launchpad memory OpenSearch domain ARN of this environment",
        )
        ssm.StringParameter(
            self,
            "MemoryAdminRoleArnParameter",
            parameter_name=ssm_parameter_name(self.region, "admin-role-arn", domain_env),
            string_value=admin_role.role_arn,
            description="FGAC master role of this environment's Launchpad memory domain",
        )

        for output_name, value in (
            ("MemoryDomainEndpoint", domain.domain_endpoint),
            ("MemoryDomainArn", domain.domain_arn),
            ("MemoryDomainName", domain.domain_name),
            ("MemoryAdminRoleArn", admin_role.role_arn),
        ):
            CfnOutput(self, output_name, value=value)
