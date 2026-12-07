"""LaunchpadMemoryStack — one environment's slice of the self-hosted Memory/KB substrate:
the extraction queue (+ DLQ), the memory-extractor Lambda, the IAM grants and the
snapshot lifecycle on the base artifacts bucket. The OpenSearch domain itself is NOT here
— it lives in the environment's `launchpad-memory-domain-<env>` stack
(`memory_domain_stack.py`) and this stack only references it: the domain/admin-role ARNs
are computed from their deterministic names, the endpoint is resolved at deploy time from
the SSM parameter the domain stack publishes. The same `MemoryDomain*` /
`MemoryAdminRoleArn` outputs are re-exported here so the backend keeps reading one stack.

Separate from launchpad-base so base can be deployed first; cross-stack references pin the
deletion order (memory before base). No CloudFormation export ties this stack to the domain
stack — `scripts/teardown.py` enforces that order instead (memory, base, then the domain)."""

import math
from pathlib import Path

from aws_cdk import CfnOutput, Duration, Stack
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_lambda_event_sources as sources
from aws_cdk import aws_sqs as sqs
from aws_cdk import aws_ssm as ssm
from constructs import Construct

from stacks.base_stack import LaunchpadBaseStack, lambda_log_group
from stacks.credential_names import model_credential_family
from stacks.memory_domain_stack import admin_role_name, regional_domain_name, ssm_parameter_name
from stacks.naming import env_name_from_context, suffixed
from stacks.principals import service_principal

LAMBDA_DIR = Path(__file__).resolve().parents[2] / "backend" / "lambdas" / "memory_extractor"

DEFAULT_EXPIRY_DAYS = 90


# Model credentials carry the environment name (`stacks/credential_names.py`): the extractor
# reads the key of whichever registry provider the hub names in a message's `embedding` /
# `extract_model` descriptor, i.e. `model_credential_family(env)`. Nothing names
# a model here: the messages do. Without an environment name it gets no grant.

# Fixed outer budget. Three initial model reads fit at the default ceiling
# (3 * (5 s connect + 120 s read) + 90 s finish reserve = 465 s).
# Token retries share the remaining time; they do not extend the invocation.
LAMBDA_TIMEOUT_SECONDS = 480
DEFAULT_EXTRACT_MODEL_READ_TIMEOUT_SECONDS = 120
# The extractor's SQS event source MaximumConcurrency (context knob
# `extract_max_concurrency`); the service minimum is 2
DEFAULT_EXTRACT_MAX_CONCURRENCY = 5
# AWS guidance: an SQS source queue's visibility timeout should be >= 6x the
# consumer Lambda's own timeout, so a retry/redrive never races a still-running
# invocation. Derived from LAMBDA_TIMEOUT_SECONDS so the two cannot drift apart.
QUEUE_VISIBILITY_TIMEOUT_SECONDS = LAMBDA_TIMEOUT_SECONDS * 6


class LaunchpadMemoryStack(Stack):
    def __init__(
        self, scope: Construct, construct_id: str, *, base: LaunchpadBaseStack, **kwargs
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        def ctx(key, default):
            return self.node.try_get_context(key) or default

        # `-c env_name=<x>` (stacks/naming.py): same rule as the base stack — every
        # fixed physical name below gets `-<x>` appended. The domain is this
        # environment's own, so its names carry the same suffix.
        self.env_name = env_name_from_context(self.node)
        domain_env = self.env_name

        def name(base: str) -> str:
            return suffixed(base, self.env_name)

        # The hub exec role's SQS statement below builds this queue's ARN by hand (no
        # cross-stack token), so the name is computed once and used in both places.
        queue_name = name(f"launchpad-memory-extract-{self.region}")

        # ---- the environment's domain: deterministic names → ARNs; endpoint from SSM ----
        # `lp-memory-<region>-<env>` and `launchpad-memory-admin-<region>-<env>` are deterministic
        # (memory_domain_stack.py), so — like the queue ARN below — their ARNs are built
        # by hand rather than imported: no export couples this stack to the domain stack.
        # Only the endpoint hostname is unknowable here; it is read at deploy time from
        # the SSM parameter the domain stack publishes (an SSM-typed CloudFormation
        # parameter), which is also why app.py makes this stack depend on that one.
        domain_arn = (
            f"arn:{self.partition}:es:{self.region}:{self.account}:"
            f"domain/{regional_domain_name(self.region, domain_env)}"
        )
        admin_role_arn = (
            f"arn:{self.partition}:iam::{self.account}:role/"
            f"{admin_role_name(self.region, domain_env)}"
        )
        domain_endpoint = ssm.StringParameter.value_for_string_parameter(
            self, ssm_parameter_name(self.region, "endpoint", domain_env)
        )

        # ---- memory-extractor Lambda role ----
        extractor_role = iam.Role(
            self,
            "MemoryExtractorRole",
            role_name=name(f"launchpad-memory-extractor-{self.region}"),
            assumed_by=service_principal("lambda"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "service-role/AWSLambdaBasicExecutionRole"
                )
            ],
        )

        # ---- extraction queue + DLQ ----
        dlq = sqs.Queue(
            self,
            "MemoryDeadLetterQueue",
            queue_name=name(f"launchpad-memory-extract-dlq-{self.region}"),
            retention_period=Duration.days(14),
            encryption=sqs.QueueEncryption.SQS_MANAGED,
        )
        queue = sqs.Queue(
            self,
            "MemoryQueue",
            queue_name=queue_name,
            visibility_timeout=Duration.seconds(QUEUE_VISIBILITY_TIMEOUT_SECONDS),
            encryption=sqs.QueueEncryption.SQS_MANAGED,
            dead_letter_queue=sqs.DeadLetterQueue(max_receive_count=3, queue=dlq),
        )

        # ---- least-privilege grants: hub exec role (S3 + SQS send only) ----
        # The exec role's policy is attached in its *home* stack (launchpad-base).
        # `queue.grant_send_messages(base.exec_role)` would embed a token for this
        # stack's queue ARN into that base-stack policy, making launchpad-base
        # depend on launchpad-memory — the reverse of the intended direction
        # (memory must depend on base, so memory deletes first) and a
        # synth-time cycle once this stack's own resources need to reference
        # base's. The queue name is a deterministic, context-free string, so the
        # ARN is built by hand instead — no cross-stack token, no cycle.
        base.artifacts.grant_read_write(base.exec_role, "memory/*")
        base.artifacts.grant_read(base.exec_role, "kb/*")
        base.exec_role.add_to_policy(
            iam.PolicyStatement(
                sid="MemoryExtractionQueueSend",
                actions=["sqs:SendMessage"],
                resources=[f"arn:{self.partition}:sqs:{self.region}:{self.account}:{queue_name}"],
            )
        )
        # launchpad-base exports the exec role's ARN although this stack does not import
        # it. A deployed launchpad-memory stack whose domain access policy names
        # `base.exec_role` does, and dropping the export would make the first
        # `cdk deploy --all` on that environment fail — CloudFormation updates
        # launchpad-base before this stack and refuses to remove an export the
        # not-yet-updated launchpad-memory still imports. Keeping the export (same
        # auto-generated name) costs nothing.
        base.export_value(base.exec_role.role_arn)
        # The domain's access policy does not name this stack's roles; it delegates to
        # IAM via the account root, so the exec role carries its own grant here. FGAC
        # then scopes it to this environment's indices (`launchpad_memory_rw_<env>`,
        # memory_bootstrap.py).
        base.exec_role.add_to_policy(
            iam.PolicyStatement(
                sid="MemoryDomainReadWrite",
                actions=["es:ESHttpGet", "es:ESHttpPost", "es:ESHttpPut", "es:ESHttpHead"],
                resources=[f"{domain_arn}/*"],
            )
        )

        # ---- least-privilege grants: extractor Lambda role ----
        base.artifacts.grant_read(extractor_role, "memory/*")
        base.artifacts.grant_read(extractor_role, "kb/*")
        queue.grant_consume_messages(extractor_role)
        # the sync message fans one `kb_ingest_doc` message per changed document
        # out onto the SAME queue — the only new grant, on this stack's own queue
        queue.grant_send_messages(extractor_role)
        extractor_role.add_to_policy(
            iam.PolicyStatement(
                sid="MemoryDomainReadWrite",
                actions=[
                    "es:ESHttpGet",
                    "es:ESHttpPost",
                    "es:ESHttpPut",
                    "es:ESHttpHead",
                    "es:ESHttpDelete",
                ],
                resources=[f"{domain_arn}/*"],
            )
        )
        # AgentCore Identity authorises
        # GetApiKeyCredentialProvider against the token VAULT
        # (`…:token-vault/default`), not against the provider ARN the call names —
        # without the vault grant every extractor invocation is denied with exactly that
        # resource in the AccessDenied message, and KB ingestion and long-term memory never run.
        # The vault is one per account+region and is not EnvName-suffixed, so the
        # vault-level grant alone does not tell environments apart: what does is the
        # Secrets Manager statement below, scoped to THIS environment's providers
        # (`launchpad-*-<env>`). The provider ARNs stay listed so the grant also
        # matches should the service start evaluating it there (same dual shape as
        # the runtime's `agent_iam._model_credential_statements`).
        family = model_credential_family(self.env_name)
        vault_arn = (
            f"arn:{self.partition}:bedrock-agentcore:{self.region}:{self.account}:"
            "token-vault/default"
        )
        if family:  # no environment name: no model credential, no grant
            extractor_role.add_to_policy(
                iam.PolicyStatement(
                    sid="ModelCredentialProvider",
                    actions=["bedrock-agentcore:GetApiKeyCredentialProvider"],
                    resources=[
                        vault_arn,
                        # this environment's family (the providers the messages name)
                        f"{vault_arn}/apikeycredentialprovider/{family}",
                    ],
                )
            )
            extractor_role.add_to_policy(
                iam.PolicyStatement(
                    sid="ModelCredentialVaultSecret",
                    actions=["secretsmanager:GetSecretValue"],
                    resources=[
                        f"arn:{self.partition}:secretsmanager:{self.region}:{self.account}:"
                        f"secret:bedrock-agentcore-identity!default/apikey/{family}-*",
                    ],
                )
            )

        configured_model_timeout = self.node.try_get_context("extract_model_read_timeout_seconds")
        model_read_timeout = float(
            DEFAULT_EXTRACT_MODEL_READ_TIMEOUT_SECONDS
            if configured_model_timeout is None else configured_model_timeout
        )
        if not math.isfinite(model_read_timeout) or not (
            1 <= model_read_timeout <= DEFAULT_EXTRACT_MODEL_READ_TIMEOUT_SECONDS
        ):
            raise ValueError("extract_model_read_timeout_seconds must be between 1 and 120")

        # ---- memory-extractor Lambda (arm64, SQS-triggered) ----
        fn = lambda_.Function(
            self,
            "MemoryExtractor",
            function_name=name(f"launchpad-memory-extractor-{self.region}"),
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.ARM_64,
            handler="handler.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_DIR)),
            role=extractor_role,
            timeout=Duration.seconds(LAMBDA_TIMEOUT_SECONDS),
            memory_size=512,
            log_group=lambda_log_group(self, "MemoryExtractorLogs"),  # a named group with retention
            environment={
                "LAUNCHPAD_MEMORY_OS_ENDPOINT": domain_endpoint,
                # this environment's index prefix (`launchpad-<env>-memory` …); the
                # extractor has no index names without it
                "LAUNCHPAD_ENV_NAME": self.env_name,
                "LAUNCHPAD_MEMORY_BUCKET": base.artifacts.bucket_name,
                "LAUNCHPAD_EXTRACT_CONTEXT_EVENTS": "4",
                "LAUNCHPAD_EXTRACT_MODEL_READ_TIMEOUT_SECONDS": str(model_read_timeout),
                # where the planner enqueues the per-document messages
                "LAUNCHPAD_MEMORY_QUEUE_URL": queue.queue_url,
            },
        )
        # one message per invocation — a `kb_ingest_doc` message is one whole
        # document's embeddings + writes, and five of them in one invocation would not fit
        # the function's timeout; Lambda's concurrency,
        # not the batch, is the parallelism — CAPPED: the event source's
        # MaximumConcurrency bounds how many invocations a large KB fan-out can launch at once
        # against the single t3.small OpenSearch node and how much of the
        # account's Lambda concurrency it may take. Context knob `extract_max_concurrency`
        # (default 5; the service minimum is 2).
        max_concurrency = int(ctx("extract_max_concurrency", str(DEFAULT_EXTRACT_MAX_CONCURRENCY)))
        if max_concurrency < 2:
            raise ValueError(
                f"extract_max_concurrency must be >= 2 (SQS event source minimum), "
                f"got {max_concurrency}"
            )
        fn.add_event_source(
            sources.SqsEventSource(queue, batch_size=1, report_batch_item_failures=True,
                                   max_concurrency=max_concurrency)
        )

        # ---- S3 lifecycle: expire memory/ snapshots on the base artifacts bucket ----
        base.artifacts.add_lifecycle_rule(
            id="memory-snapshot-expiry",
            prefix="memory/",
            expiration=Duration.days(int(ctx("memory_event_expiry_days", DEFAULT_EXPIRY_DAYS))),
        )

        # The domain values are re-exported so `memory_bootstrap.memory_resources()` keeps
        # reading one stack per environment (and assumes `MemoryAdminRoleArn` for every
        # OpenSearch call).
        for output_name, value in (
            ("MemoryDomainEndpoint", domain_endpoint),
            ("MemoryDomainArn", domain_arn),
            ("MemoryDomainName", regional_domain_name(self.region, domain_env)),
            ("MemoryQueueUrl", queue.queue_url),
            ("MemoryQueueArn", queue.queue_arn),
            ("MemoryExtractorRoleArn", extractor_role.role_arn),
            ("MemoryExtractorFunctionName", fn.function_name),
            ("MemoryAdminRoleArn", admin_role_arn),
        ):
            CfnOutput(self, output_name, value=value)
