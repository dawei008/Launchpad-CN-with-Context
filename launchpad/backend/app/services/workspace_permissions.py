"""The IAM contract of the workspace bootstrap job, written down.

`workspace_bootstrap.STAGES` provisions a workspace with the hub's own credentials — the EC2
instance role of `infra/ec2/launchpad-cn-ec2.yaml` for a same-account workspace, the assumed
spoke role for a cross-account one. Which IAM actions each stage issues, and on which resource,
is declared here, where a test can read it: the backend suite stubs AWS, the template tests
check the policy's shape, and the one live check (`validate-access`) runs only when an operator
registers a workspace. Without the declaration, an ops policy that pins its ECR, SSM and
CodeBuild statements to the stack's region goes unnoticed until a same-account
workspace in the hub's OTHER region fails at `validate-access` with
`ecr DescribeRepositories … AccessDeniedException`.

One ``Need`` per IAM action a stage issues,
derived by reading each ``_stage_*`` function and the wrappers it calls (the ``source`` field
names them), with the resource expressed the way the SERVICE evaluates it —
``{partition}`` / ``{region}`` / ``{account}`` are the WORKSPACE's values, and an action that
takes no resource-level permission (or that the stage issues without naming a resource) is
``"*"``. ``backend/tests/consistency/test_workspace_permissions.py``
renders the hub template's policy for a (hub region, parameters) pair and checks every need
against it for a workspace region — the hermetic twin of the live `validate-access` stage.

Honesty rules for this table: a need lists what the code calls, not what a tidier policy
would grant; a call the stage issues only under a condition (an adopted role whose trust policy
drifted, the hub-colocated memory stage) says so in ``when``; a stage whose failure DEGRADES the
workspace instead of failing the job (registry defaults, memory, observability,
policy — see each stage's docstring) marks its needs ``degrades=True`` so the evaluator reports
them apart from the ones that stop the bootstrap.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.services.workspace_bootstrap import STAGE_ORDER

#: the resource shapes the stages build. ``resource_name()`` appends ``-<env>`` to the base
#: names (`core/naming.py`); the roles and the bucket are written out with it, because the
#: hub role's IAM and S3 statements name THIS environment's (`…-${EnvName}`) — `{env}` is
#: filled by `Need.render(env_name=…)`. The others keep the trailing ``*`` their statements
#: cover. The repository, the build project and the interceptor function are written out
#: with it for the same reason (a prefix there would be every environment's).
_EXEC_ROLE = "arn:{partition}:iam::{account}:role/launchpad-agent-execution-role-{region}-{env}"
_GATEWAY_ROLE = "arn:{partition}:iam::{account}:role/launchpad-gateway-role-{region}-{env}"
_CODEBUILD_ROLE = "arn:{partition}:iam::{account}:role/launchpad-codebuild-role-{region}-{env}"
_MEMORY_ADMIN_ROLE = "arn:{partition}:iam::{account}:role/launchpad-memory-admin-{region}-{env}"
_ECR_REPO = "arn:{partition}:ecr:{region}:{account}:repository/launchpad-agents-{env}"
_BUCKET = "arn:{partition}:s3:::launchpad-artifacts-{account}-{region}-{env}"
_BUCKET_OBJECTS = "arn:{partition}:s3:::launchpad-artifacts-{account}-{region}-{env}/*"
_CODEBUILD_PROJECT = (
    "arn:{partition}:codebuild:{region}:{account}:project/launchpad-agent-builder-{env}")
_IDENTITY_SECRET = (
    "arn:{partition}:secretsmanager:{region}:{account}:secret:bedrock-agentcore-identity!*"
)
#: model-provider key parameters carry the environment name (`core/model_credential_names.py`);
#: the EC2 template grants exactly `launchpad-*-<EnvName>-api-key`, so the need names the same
#: family — `{env}` is the fourth placeholder, filled by `Need.render(env_name=…)`
_PROVIDER_PARAMETER = (
    "arn:{partition}:ssm:{region}:{account}:parameter/launchpad-*-{env}-api-key"
)
_POLICY_LOG_GROUP = "arn:{partition}:logs:{region}:{account}:log-group:/launchpad/policy/decisions*"
_SPANS_LOG_GROUP = "arn:{partition}:logs:{region}:{account}:log-group:aws/spans:*"
# the service-linked-role path uses the partition-invariant service principal
_APP_SIGNALS_SLR = (
    "arn:{partition}:iam::{account}:role/aws-service-role/"
    "application-signals.cloudwatch.amazonaws.com/*"  # cn-lint: allow
)
_CLOUDTRAIL_CHANNEL = (
    "arn:{partition}:cloudtrail:{region}:{account}:channel/aws-service-channel/*"
)

_IAM_ROLE_ACTIONS = ("CreateRole", "GetRole", "TagRole", "ListRoleTags", "PutRolePolicy")


@dataclass(frozen=True)
class Need:
    """One IAM action a bootstrap stage issues.

    ``resource`` is the ARN pattern the SERVICE authorises the call against, with the
    workspace's ``{partition}`` / ``{region}`` / ``{account}`` as placeholders; ``"*"`` for an
    action without resource-level permissions, or for a call the stage issues without naming a
    resource (a call that lists without a filter is authorised against the wildcard resource —
    `repository/*` for ECR — which a resource-scoped statement never matches;
    the ``validate-access`` probes use the by-name shapes for that reason).
    """

    stage: str
    service: str  # the IAM action prefix (`bedrock-agentcore`, not the client name)
    action: str
    resource: str
    source: str  # the function that issues it
    when: str = ""  # a condition the call depends on ("" = every run)
    degrades: bool = False  # True: a denial degrades the stage's feature, never fails the job
    implicit: bool = False  # True: no IAM permission is required (sts:GetCallerIdentity)
    # the tags the RESOURCE carries when the call is issued (a role the bootstrap
    # created is tagged in its CreateRole call), for a statement whose Condition reads
    # `iam:ResourceTag/<key>`; () = the call is made against an untagged (or unknown) resource.
    tags: tuple[tuple[str, str], ...] = ()
    # True: the call names the environment's permissions boundary (`CreateRole`) or is made
    # on a role that carries it (`PutRolePolicy`, `DeleteRolePolicy`, `DeleteRole`,
    # `UpdateAssumeRolePolicy`) — the hub role's statements for those actions hold only
    # then (`services/role_boundary.py`).
    boundary: bool = False
    # `iam:PassRole` only: the service the role is handed to (`bedrock-agentcore`, `lambda`,
    # `codebuild`); the hub role passes a role to these three and to nothing else.
    passed_to: str = ""

    @property
    def key(self) -> str:
        return f"{self.service}:{self.action}"

    @property
    def label(self) -> str:
        return f"{self.stage} · {self.key} on {self.resource}"

    def render(self, *, partition: str, region: str, account: str, env_name: str = "") -> str:
        """The need's resource for one workspace. ``env_name`` is the environment the hub
        runs as (the template's `EnvName`); only the resources that carry it use it."""
        return self.resource.format(partition=partition, region=region, account=account,
                                    env=env_name)


#: Every role `workspace_iam.ensure_role` creates carries these tags from its
#: CreateRole call on — before any trust write — so a Condition on `iam:ResourceTag/
#: launchpad:workspace` is satisfied for the bootstrap's own roles and fails for the hub's
#: CDK-made twins (tagged `launchpad:managed` only) and any other untagged role.
_WORKSPACE_ROLE_TAGS: tuple[tuple[str, str], ...] = (
    ("launchpad:workspace", "<workspace id>"),
    ("launchpad:managed", "true"),
)


def _role_needs(stage: str, role: str, source: str) -> list[Need]:
    """`workspace_iam.ensure_role`: create, else adopt (GetRole; ListRoleTags when GetRole
    returns no Tags; TagRole when the owner tag names a retired workspace;
    UpdateAssumeRolePolicy when the stored trust document differs) — then PutRolePolicy.
    The refresh is granted by the template's `IamAdoptWorkspaceRoles` statement, which names
    the four role shapes the bootstrap adopts (the gateway and CodeBuild
    roles among them) under the `launchpad:workspace` tag Condition."""
    out = [Need(stage, "iam", action, role, source,
                boundary=action in ("CreateRole", "PutRolePolicy"))
           for action in _IAM_ROLE_ACTIONS]
    out.append(
        Need(
            stage, "iam", "UpdateAssumeRolePolicy", role, source,
            when="an adopted role whose trust policy differs from the one the stage builds "
                 "(a resumed bootstrap after a trust-policy change)",
            tags=_WORKSPACE_ROLE_TAGS,
            # ... and the boundary: the tag is one the hub can put on a role itself
            boundary=True,
        )
    )
    return out


def _probe_needs() -> list[Need]:
    """`_PROBES` + `_caller_identity` + `_refuse_foreign_resources` of `_stage_validate_access`.
    The control-plane and S3 probes list on `*` (`list_gateways(maxResults=1)`,
    `list_buckets()` — no per-resource shape exists and the policy grants both on `*`); ECR,
    CodeBuild and IAM are probed BY NAME against the resource the owning stage creates
    (`describe_repositories(repositoryNames=[<repo>])`, `batch_get_projects(names=[<project>])`,
    `get_role(RoleName=<execution role>)`), a not-found answer counting as usable — the shapes
    the resource-scoped ops policy grants (unfiltered lists are authorised
    against `repository/*` / `*`)."""
    s = "validate-access"
    src = "_stage_validate_access"
    return [
        Need(s, "sts", "GetCallerIdentity", "*", f"{src} → _caller_identity", implicit=True),
        Need(s, "bedrock-agentcore", "ListGateways", "*", f"{src} → _probe"),
        Need(s, "s3", "ListAllMyBuckets", "*", f"{src} → _probe (list_buckets)"),
        Need(s, "ecr", "DescribeRepositories", _ECR_REPO,
             f"{src} → _probe (describe_repositories(repositoryNames=[ecr_repo_name()]))"),
        Need(s, "codebuild", "BatchGetProjects", _CODEBUILD_PROJECT,
             f"{src} → _probe (batch_get_projects(names=[codebuild_project_name()]))"),
        Need(s, "iam", "GetRole", _EXEC_ROLE,
             f"{src} → _probe (get_role(RoleName=<regional execution role>))"),
        Need(s, "bedrock-agentcore", "ListGateways", "*",
             f"{src} → _refuse_foreign_resources → _find_gateway"),
        Need(s, "codebuild", "BatchGetProjects", _CODEBUILD_PROJECT,
             f"{src} → _refuse_foreign_resources → _project_exists"),
    ]


def _iam_stage_needs() -> list[Need]:
    src = "_stage_iam → workspace_iam.ensure_role"
    return _role_needs("iam", _EXEC_ROLE, src) + _role_needs("iam", _GATEWAY_ROLE, src)


def _model_credential_needs() -> list[Need]:
    s = "model-credential"
    control = f"{s} → model_credential.ensure_provider_credentials"
    out = [
        Need(s, "bedrock-agentcore", "GetApiKeyCredentialProvider", "*", control),
        Need(s, "bedrock-agentcore", "CreateApiKeyCredentialProvider", "*", control,
             when="first run in the region (the provider does not exist yet)"),
        Need(s, "bedrock-agentcore", "UpdateApiKeyCredentialProvider", "*", control,
             when="re-run (the key is rotated in place)"),
    ]
    # Identity stores the provider as a Secrets Manager secret in the
    # CALLER's account and authorises Create/Update against the caller.
    secret_src = f"{control} (Identity's own secret, authorised against the caller)"
    for action in ("CreateSecret", "PutSecretValue", "UpdateSecret", "DescribeSecret",
                   "TagResource"):
        out.append(Need(s, "secretsmanager", action, _IDENTITY_SECRET, secret_src))
    out.append(
        Need(
            s, "ssm", "GetParameter", _PROVIDER_PARAMETER,
            f"{s} → model_credential.ensure_registry_credentials",
            when="a model provider is registered",
            degrades=True,  # a ClientError leaves the provider `not configured`, never fails
            # granted on `*` by AmazonSSMManagedInstanceCore (the SSM agent's managed policy),
            # so this one need is region-independent even under the scoped statement
        )
    )
    return out


def _storage_needs() -> list[Need]:
    s = "storage"
    bucket_src = "_stage_storage → _ensure_bucket"
    out = [Need(s, "s3", "CreateBucket", _BUCKET, bucket_src)]
    for action in ("PutBucketPublicAccessBlock", "PutBucketVersioning",
                   "PutEncryptionConfiguration", "PutBucketPolicy"):
        out.append(Need(s, "s3", action, _BUCKET, bucket_src))
    repo_src = "_stage_storage → _ensure_repository"
    out.append(Need(s, "ecr", "DescribeRepositories", _ECR_REPO,
                    f"{repo_src} (describe_repositories(repositoryNames=[<repo>]))"))
    out.append(Need(s, "ecr", "CreateRepository", _ECR_REPO, repo_src,
                    when="first run in the region"))
    return out


def _codebuild_needs() -> list[Need]:
    s = "codebuild"
    out = _role_needs(s, _CODEBUILD_ROLE, "_stage_codebuild → workspace_iam.ensure_role")
    out += [
        Need(s, "codebuild", "BatchGetProjects", _CODEBUILD_PROJECT,
             "_stage_codebuild → _project_exists"),
        Need(s, "codebuild", "CreateProject", _CODEBUILD_PROJECT, "_stage_codebuild",
             when="first run in the region"),
        Need(s, "iam", "PassRole", _CODEBUILD_ROLE,
             "_stage_codebuild (create_project serviceRole=<codebuild role>)",
             when="first run in the region", passed_to="codebuild"),
        Need(s, "codebuild", "UpdateProject", _CODEBUILD_PROJECT, "_stage_codebuild"),
    ]
    return out


def _gateway_needs() -> list[Need]:
    s = "gateway"
    src = "_stage_gateway → gateway_bootstrap.ensure_gateway"
    return [
        Need(s, "bedrock-agentcore", "ListGateways", "*", src),
        Need(s, "bedrock-agentcore", "GetGateway", "*", src),
        Need(s, "bedrock-agentcore", "CreateGateway", "*", src,
             when="first run in the region"),
        Need(s, "iam", "PassRole", _GATEWAY_ROLE, f"{src} (create_gateway roleArn=<gateway role>)",
             when="first run in the region", passed_to="bedrock-agentcore"),
    ]


def _registry_needs() -> list[Need]:
    """The Registry is the local ledger: the identifier costs no AWS call. The default
    import speaks MCP to the workspace's own gateway and uploads the sample skill —
    best-effort, the stage stays green with the reason in its detail."""
    s = "registry"
    src = "_stage_registry → registry_console.ensure_default_records"
    return [
        Need(s, "bedrock-agentcore", "InvokeGateway", "*",
             f"{src} → mcp_client.tools_list (SigV4 MCP tools/list on the workspace gateway)",
             when="the resource map carries gateway_url", degrades=True),
        Need(s, "s3", "PutObject", _BUCKET_OBJECTS,
             f"{src} → upload_skill_bundle (sample skill upload, a version of its own)",
             degrades=True),
        # A refresh of the sample is another version (`skills/_v/<id>/<name>/`).
        # The version it replaces is removed when it was never approved (list, then
        # delete — `_drop_superseded_version`), and a half-written one is removed again.
        Need(s, "s3", "ListBucket", _BUCKET,
             f"{src} → _drop_superseded_version (list the sample version that was never "
             "approved)", degrades=True),
        Need(s, "s3", "DeleteObject", _BUCKET_OBJECTS,
             f"{src} → _drop_superseded_version / a failed upload (DeleteObjects of a "
             "version no record names)", degrades=True),
    ]


def _memory_needs() -> list[Need]:
    """Only a workspace in the hub's own account+region inherits the self-hosted
    substrate; anywhere else records `memory_unavailable_reason` with NO AWS call."""
    s = "memory"
    return [
        Need(s, "sts", "AssumeRole", _MEMORY_ADMIN_ROLE,
             "_stage_memory → aws_clients.opensearch_http(admin=<memory_admin_role_arn>)",
             when="hub-colocated workspace only (same account+region as the hub)",
             degrades=False),
    ]


def _observability_needs() -> list[Need]:
    """Transaction Search is a per-region X-Ray setting; the stage degrades on any
    ClientError / BotoCoreError (`unavailable · <code>`)."""
    s = "observability"
    policy = "_stage_observability → ensure_spans_resource_policy"
    xray = "_stage_observability → observability_bootstrap.ensure_transaction_search"
    out = [
        Need(s, "logs", "DescribeResourcePolicies", "*", policy, degrades=True),
        Need(s, "logs", "PutResourcePolicy", "*", policy,
             when="the region has no TransactionSearchXRayAccess policy yet", degrades=True),
        Need(s, "xray", "GetTraceSegmentDestination", "*", xray, degrades=True),
        Need(s, "xray", "UpdateTraceSegmentDestination", "*", xray,
             when="Transaction Search is not on yet", degrades=True),
    ]
    # UpdateTraceSegmentDestination is also authorised against the caller
    # for Application Signals discovery, its service-linked role and a CloudTrail channel.
    side = f"{xray} (side effects of UpdateTraceSegmentDestination)"
    out += [
        Need(s, "application-signals", "StartDiscovery", "*", side,
             when="Transaction Search is not on yet", degrades=True),
        Need(s, "iam", "CreateServiceLinkedRole", _APP_SIGNALS_SLR, side,
             when="first enablement in the account", degrades=True),
        Need(s, "cloudtrail", "CreateServiceLinkedChannel", _CLOUDTRAIL_CHANNEL, side,
             when="Transaction Search is not on yet", degrades=True),
    ]
    return out


def _policy_needs() -> list[Need]:
    s = "policy"
    src = "_stage_policy → policy_audit.ensure_decision_log_group"
    return [
        Need(s, "logs", "CreateLogGroup", _POLICY_LOG_GROUP, src, degrades=True),
        Need(s, "logs", "PutRetentionPolicy", _POLICY_LOG_GROUP, src,
             when="log_group_retention_days > 0", degrades=True),
    ]


#: stage name → the IAM actions it issues. Every entry of ``STAGE_ORDER`` is a key; `finalize`
#: is ledger-only (it checks the resource map and flips the row to `ready`).
STAGE_NEEDS: dict[str, tuple[Need, ...]] = {
    "validate-access": tuple(_probe_needs()),
    "iam": tuple(_iam_stage_needs()),
    "model-credential": tuple(_model_credential_needs()),
    "storage": tuple(_storage_needs()),
    "codebuild": tuple(_codebuild_needs()),
    "gateway": tuple(_gateway_needs()),
    "registry": tuple(_registry_needs()),
    "memory": tuple(_memory_needs()),
    "observability": tuple(_observability_needs()),
    "policy": tuple(_policy_needs()),
    "finalize": (),
}

assert list(STAGE_NEEDS) == STAGE_ORDER, (list(STAGE_NEEDS), STAGE_ORDER)

#: The IAM actions the CONSOLE (a request thread, not a bootstrap stage) issues
#: with the hub's own credentials when a member or administrator types a model-provider API key:
#: `model_probe.ModelProbeHooks.store_api_key` writes + tags the row's SSM SecureString and
#: `forget_api_key` deletes it with the provider; `register_credential` then reads it back (the
#: `ReadLaunchpadSecretParameters` grant). Evaluated against the HUB region only (the
#: console always writes to the hub's own account / region, `default_workspace_context`);
#: `tests/consistency/test_workspace_permissions.py` names the granting statement.
CONSOLE_STAGE = "console · model-provider key"
CONSOLE_NEEDS: tuple[Need, ...] = (
    Need(CONSOLE_STAGE, "ssm", "PutParameter", _PROVIDER_PARAMETER,
         "routers/model_providers → ModelProbeHooks.store_api_key"),
    Need(CONSOLE_STAGE, "ssm", "AddTagsToResource", _PROVIDER_PARAMETER,
         "ModelProbeHooks.store_api_key (best-effort tag launchpad:managed)", degrades=True),
    Need(CONSOLE_STAGE, "ssm", "GetParameter", _PROVIDER_PARAMETER,
         "ModelProbeHooks.store_api_key → register_credential (read back for Identity)"),
    Need(CONSOLE_STAGE, "ssm", "DeleteParameter", _PROVIDER_PARAMETER,
         "routers/model_providers DELETE → ModelProbeHooks.forget_api_key", degrades=True),
)

#: The IAM actions the hub-only ``policy-interceptor`` bootstrap stage
#: (`services/policy_interceptor.ensure_interceptor`) issues with the hub's own credentials, in
#: the HUB region (the governed gateway is the hub's `launchpad-gw[-env]`). Not a workspace
#: stage: `tests/consistency/test_workspace_permissions.py` names the granting statements.
INTERCEPTOR_STAGE = "hub · policy-interceptor"
_INTERCEPTOR_FUNCTION = (
    "arn:{partition}:lambda:{region}:{account}:function:launchpad-policy-interceptor-{env}")
_INTERCEPTOR_ROLE = "arn:{partition}:iam::{account}:role/launchpad-policy-interceptor-{env}"
_SRC_INTERCEPTOR = "policy_interceptor.ensure_interceptor"
INTERCEPTOR_NEEDS: tuple[Need, ...] = (
    *(Need(INTERCEPTOR_STAGE, "iam", a, _INTERCEPTOR_ROLE, _SRC_INTERCEPTOR,
           boundary=a in ("CreateRole", "PutRolePolicy"),
           passed_to="lambda" if a == "PassRole" else "")
      for a in ("CreateRole", "GetRole", "TagRole", "PutRolePolicy", "PassRole")),
    # the hub's gateway role is the CDK stack's, made with the same boundary
    # (infra/stacks/base_stack.py) — without it this write would be denied
    Need(INTERCEPTOR_STAGE, "iam", "PutRolePolicy", _GATEWAY_ROLE,
         f"{_SRC_INTERCEPTOR} (the gateway role's lambda:InvokeFunction grant)",
         boundary=True),
    Need(INTERCEPTOR_STAGE, "s3", "PutObject", _BUCKET_OBJECTS,
         f"{_SRC_INTERCEPTOR} → ensure_engine_key (policy/gateway/<gw>/engine-key)"),
    *(Need(INTERCEPTOR_STAGE, "lambda", a, _INTERCEPTOR_FUNCTION, _SRC_INTERCEPTOR)
      for a in ("CreateFunction", "GetFunctionConfiguration", "UpdateFunctionCode",
                "UpdateFunctionConfiguration", "TagResource")),
    *(Need(INTERCEPTOR_STAGE, "ec2", a, "*", f"{_SRC_INTERCEPTOR} (the VpcConfig check)")
      for a in ("DescribeSecurityGroups", "DescribeSubnets", "DescribeVpcs",
                "GetSecurityGroupsForVpc")),
    *(Need(INTERCEPTOR_STAGE, "logs", a,
           "arn:{partition}:logs:{region}:{account}:log-group:/aws/lambda/"
           "launchpad-policy-interceptor*", f"{_SRC_INTERCEPTOR} → ensure_log_group")
      for a in ("CreateLogGroup", "TagResource", "PutRetentionPolicy")),
    Need(INTERCEPTOR_STAGE, "logs", "FilterLogEvents",
         "arn:{partition}:logs:{region}:{account}:log-group:/aws/lambda/"
         "launchpad-policy-interceptor*",
         "policy_audit.GatewayDecisionIngester.poll_once (B5, every 20 s)"),
    Need(INTERCEPTOR_STAGE, "bedrock-agentcore", "UpdateGateway", "*",
         "scripts/attach_policy_interceptor.py → gateway_bootstrap.set_interceptor",
         when="the operator attaches / detaches with the user's go"),
)

#: the sentence `ensure_spans_resource_policy` places as the X-Ray write target — listed for
#: the evaluator's resource table, not issued by the hub (X-Ray writes it)
SPANS_LOG_GROUP = _SPANS_LOG_GROUP


def needs(*, stages: tuple[str, ...] | None = None, include_degrading: bool = True,
          include_conditional: bool = True, include_implicit: bool = False) -> list[Need]:
    """The flattened manifest, filtered."""
    out: list[Need] = []
    for stage in stages or STAGE_ORDER:
        for need in STAGE_NEEDS[stage]:
            if need.implicit and not include_implicit:
                continue
            if need.degrades and not include_degrading:
                continue
            if need.when and not include_conditional:
                continue
            out.append(need)
    return out
