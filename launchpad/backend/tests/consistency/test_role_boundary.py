"""Everything the back end writes into a role fits inside the environment's permissions
boundary (`infra/ec2/launchpad-host-state.yaml`, `launchpad-role-boundary-<env>`).

The hub's own role may create a role, or write a policy into one, only while that policy is
the role's boundary (`infra/tests/test_host_role_escalation.py` evaluates that half). A
boundary is silent about what it removes: a statement outside it is accepted by
`PutRolePolicy` and then simply does not hold — the deploy succeeds and the Agent is denied
at its first call. So this file is the gate for the other direction, read two ways:

* statically — every IAM action literal in the modules that build such a policy is an
  action the boundary allows (a new service or action in a builder fails here until the
  boundary names it, on purpose and in review);
* by building — the documents those modules produce for a real-shaped environment are
  inside the boundary statement by statement, action AND resource (`_inside`: a wildcard of
  the document may only be absorbed by a wildcard of the boundary).

And the other half of the mechanism: every `CreateRole` the back end issues with the hub's
credentials names the boundary (`services/role_boundary.py`), by the name the template gives
it; a cross-account workspace, where the hub acts as the spoke account's role, names none.
"""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path
from typing import Any

import pytest

from app.core import naming
from app.schemas.agent import AgentSpec
from app.services import (
    agent_iam,
    policy_interceptor,
    role_boundary,
    workspace_iam,
)
from app.services.workspace import WorkspaceContext
from tests.consistency import iam_policy_eval as ev

APP = Path(__file__).resolve().parents[2] / "app"
STATE_TEMPLATE = ev.REPO_ROOT / "infra" / "ec2" / "launchpad-host-state.yaml"
ACCOUNT = "123456789012"
REGION = "cn-northwest-1"
PARTITION = "aws-cn"
ENV = "t1"  # tests/conftest.py's environment
BUCKET = f"launchpad-artifacts-{ACCOUNT}-{REGION}-{ENV}"
ECR_REPO = f"arn:{PARTITION}:ecr:{REGION}:{ACCOUNT}:repository/launchpad-agents-{ENV}"

#: the modules that assemble a policy for a role the hub writes. A module that calls
#: `put_role_policy` and is not listed fails `test_every_module_that_writes_a_role_is_read`.
POLICY_BUILDERS = (
    "services/agent_iam.py",
    # rewrites the memory statements of a role an earlier release made (the operator's
    # narrowing step): the document is `agent_iam`'s, with fewer actions on less
    "services/memory_access.py",
    "services/workspace_iam.py",
    "services/identity_scope.py",
    "services/policy_interceptor.py",
    "services/policy_engines.py",
    "evaluation/plan/assets.py",
    "templates/eval_worker/__init__.py",
)
#: `service:Name` literals in those modules that are not actions of a role's policy
NOT_POLICY_ACTIONS = {
    "sts:AssumeRole",  # the Action of a trust policy, never of a permissions policy
    # condition keys
    "s3:prefix", "lambda:SourceFunctionArn", "elasticfilesystem:AccessPointArn",
    "s3files:AccessPointArn",
}
_SERVICES = ("bedrock-agentcore", "s3", "s3files", "ecr", "logs", "xray", "cloudwatch",
             "secretsmanager", "lambda", "es", "aoss", "sqs", "sns", "kms", "ec2", "iam",
             "sts", "ssm", "elasticfilesystem", "bedrock", "codebuild", "dynamodb", "events",
             "cloudformation", "states", "execute-api")
_ACTION = re.compile(r"""["']({}):([A-Za-z*]+)["']""".format("|".join(_SERVICES)))


def boundary_statements() -> list[dict[str, Any]]:
    template = ev.load_template(STATE_TEMPLATE)
    scope = ev.template_scope(template, region=REGION, account=ACCOUNT, partition=PARTITION,
                              parameters={"EnvName": ENV})
    resource = template["Resources"]["RoleBoundary"]
    assert resource["Type"] == "AWS::IAM::ManagedPolicy"
    return ev.render(resource["Properties"]["PolicyDocument"]["Statement"], scope)


def _as_list(value: Any) -> list:
    return value if isinstance(value, list) else [value]


BOUNDARY = [(a, r) for s in boundary_statements()
            for a in _as_list(s["Action"]) for r in _as_list(s["Resource"])]


def _inside(pattern: str, outer: str, *, fold: bool = False) -> bool:
    """Every string `pattern` matches is matched by `outer`: a `*` of the inner pattern may
    only be absorbed by a `*` of the outer one, never by a literal or a `?`."""
    if fold:
        pattern, outer = pattern.lower(), outer.lower()
    regex = "".join(".*" if c == "*" else "[^*]" if c == "?" else re.escape(c) for c in outer)
    return re.fullmatch(regex, pattern, re.S) is not None


def outside(document: dict[str, Any]) -> list[tuple[str | None, str, str]]:
    """The (Sid, action, resource) triples of a policy document's Allow statements that
    the boundary does not cover. A Deny narrows and needs no cover."""
    out = []
    for statement in document["Statement"]:
        if statement.get("Effect", "Allow") != "Allow":
            continue
        for action in _as_list(statement["Action"]):
            for resource in _as_list(statement["Resource"]):
                if not any(_inside(action, a, fold=True) and _inside(resource, r)
                           for a, r in BOUNDARY):
                    out.append((statement.get("Sid"), action, resource))
    return out


def test_a_wildcard_is_inside_another_only_when_the_outer_one_absorbs_it():
    assert _inside("s3:GetObject", "s3:GetObject*", fold=True)
    assert _inside("S3:getobject", "s3:GetObject", fold=True)
    assert not _inside("s3:GetObject*", "s3:GetObject", fold=True)
    assert not _inside("s3:*", "s3:GetObject*", fold=True)
    assert _inside("arn:x:s3:::b-r-t1/skills/*", "arn:x:s3:::b-*-t1/*")
    assert not _inside("arn:x:s3:::b-*", "arn:x:s3:::b-*-t1")
    assert not _inside("arn:x:s3:::B-r-t1", "arn:x:s3:::b-*-t1")  # resources keep their case
    assert _inside("anything", "*") and _inside("*", "*") and not _inside("*", "a*")
    # and `outside` reports exactly the uncovered pairs, Deny statements never
    document = {"Statement": [
        {"Sid": "In", "Effect": "Allow", "Action": ["s3:GetObject"],
         "Resource": f"arn:{PARTITION}:s3:::{BUCKET}/skills/a"},
        {"Sid": "Out", "Effect": "Allow", "Action": ["s3:GetObject", "iam:PassRole"],
         "Resource": [f"arn:{PARTITION}:s3:::{BUCKET}/k", f"arn:{PARTITION}:s3:::other/k"]},
        {"Sid": "Deny", "Effect": "Deny", "Action": "iam:*", "Resource": "*"},
    ]}
    assert outside(document) == [
        ("Out", "s3:GetObject", f"arn:{PARTITION}:s3:::other/k"),
        ("Out", "iam:PassRole", f"arn:{PARTITION}:s3:::{BUCKET}/k"),
        ("Out", "iam:PassRole", f"arn:{PARTITION}:s3:::other/k"),
    ]


# ---------------------------------------------------------------------------
# statically: the actions the builders name
# ---------------------------------------------------------------------------


def test_every_module_that_writes_a_role_is_read():
    writers = sorted(
        str(path.relative_to(APP)) for path in APP.rglob("*.py")
        if "put_role_policy(" in path.read_text(encoding="utf-8")
    )
    assert writers, "no module writes a role policy any more?"
    assert set(writers) <= set(POLICY_BUILDERS), sorted(set(writers) - set(POLICY_BUILDERS))
    for name in POLICY_BUILDERS:
        assert (APP / name).is_file(), name


@pytest.mark.parametrize("module", POLICY_BUILDERS)
def test_every_action_a_policy_builder_names_is_an_action_of_the_boundary(module):
    source = (APP / module).read_text(encoding="utf-8")
    named = {f"{service}:{name}" for service, name in _ACTION.findall(source)}
    named -= NOT_POLICY_ACTIONS
    uncovered = sorted(a for a in named
                       if not any(_inside(a, allowed, fold=True) for allowed, _ in BOUNDARY))
    assert uncovered == [], (
        f"{module} names {uncovered}, which the permissions boundary of the roles the host "
        "makes (infra/ec2/launchpad-host-state.yaml, RoleBoundary) does not allow: written "
        "into a role, the grant would be accepted and have no effect. Add the action to the "
        "boundary first — and say in the review why a role made by the host needs it"
    )


def test_the_static_reading_finds_the_actions_it_is_there_for():
    """The reading is a regular expression: prove it sees what the builders hold."""
    seen = {
        f"{service}:{name}"
        for module in POLICY_BUILDERS
        for service, name in _ACTION.findall((APP / module).read_text(encoding="utf-8"))
    }
    assert {"bedrock-agentcore:GetResourceApiKey", "secretsmanager:GetSecretValue",
            "s3:GetObject", "es:ESHttpPost", "sqs:SendMessage", "lambda:InvokeFunction",
            "ec2:CreateNetworkInterface", "logs:PutLogEvents", "s3files:ClientMount",
            "elasticfilesystem:ClientWrite", "ecr:PutImage"} <= seen
    assert NOT_POLICY_ACTIONS <= seen  # each exclusion is still a literal somebody wrote


# ---------------------------------------------------------------------------
# by building: the documents, statement by statement
# ---------------------------------------------------------------------------

CTX = agent_iam.RoleContext(
    account_id=ACCOUNT, region=REGION, artifacts_bucket=BUCKET, ecr_repo_arn=ECR_REPO,
    partition=PARTITION, dns_suffix="amazonaws.com.cn",
    memory_store_id=f"launchpad_memory-{ENV}", memory_bucket=BUCKET,
    memory_queue_arn=f"arn:{PARTITION}:sqs:{REGION}:{ACCOUNT}:launchpad-memory-extract-"
                     f"{REGION}-{ENV}",
    memory_domain_arn=f"arn:{PARTITION}:es:{REGION}:{ACCOUNT}:domain/lp-memory-{REGION}-{ENV}",
)
S3_FILES_AP = (f"arn:{PARTITION}:s3files:{REGION}:{ACCOUNT}:file-system/fs-abc"
               "/access-point/ap-1")
EFS_AP = f"arn:{PARTITION}:elasticfilesystem:{REGION}:{ACCOUNT}:access-point/fsap-1"
NETWORK = {"subnets": ["subnet-1"], "security_groups": ["sg-1"]}


def _spec(**over: Any) -> AgentSpec:
    base = {"name": "probe", "method": "zip_runtime", "system_prompt": "p"}
    return AgentSpec(**{**base, **over})


AGENT_ID = "0123456789abcdef0123456789abcdef"   # a memory grant is one agent's
AGENT_SPECS = {
    "plain": {},
    "no memory": {"memory": {"short_term": False, "long_term": False}},
    "memory, both terms": {"memory": {"short_term": True, "long_term": True}},
    # a spec stored before 1.0.10 may still carry this key: it grants nothing now
    "stored knowledge bases": {"knowledge_bases": [{"kb_id": "KBONE"}, {"kb_id": "KBTWO"}]},
    "builtin tools": {"tools": [{"type": "builtin", "name": "code-interpreter"},
                                {"type": "builtin", "name": "browser"}]},
    "gateway tool": {"tools": [{"type": "gateway", "name": f"launchpad-gw-{ENV}"}]},
    "gateway tool by id": {"tools": [{"type": "gateway", "name": "g",
                                      "config": {"gateway_id": "launchpad-gw-abc1234567"}}]},
    "skills": {"skills": [f"s3://{BUCKET}/skills/alpha/"]},
    "a2a": {"protocol": "a2a"},
    "container source": {"method": "byoc",
                         "byoc": {"artifact_kind": "container_source", "upload_id": "u1"}},
}


@pytest.mark.parametrize("which", sorted(AGENT_SPECS))
def test_an_agents_capability_policy_is_inside_the_boundary(which):
    document = agent_iam.policy_document(
        _spec(**AGENT_SPECS[which]), CTX, agent_id=AGENT_ID)
    assert document["Statement"], which
    assert outside(document) == []


def test_the_spec_matrix_reaches_every_statement_the_capability_policy_can_hold():
    """The matrix above is only as good as what it makes the builder emit: the Sids it
    produces, against the Sids the builder's source can produce. A new statement added to
    `policy_document` without a spec here is checked by its actions alone (the static test)
    — this says so by name instead of passing silently."""
    emitted = {
        s["Sid"] for which in AGENT_SPECS
        for s in agent_iam.policy_document(
            _spec(**AGENT_SPECS[which]), CTX, agent_id=AGENT_ID)["Statement"]}
    source = (APP / "services" / "agent_iam.py").read_text(encoding="utf-8")
    start = source.index("def _tool_auth_statements")
    end = source.index("# ─── the evaluation worker's execution role")
    possible = set(re.findall(r'"Sid": "(\w+)"', source[start:end]))
    assert emitted <= possible
    # the statements that need a registered Connection or a mounted peer in the ledger to
    # be emitted; their actions are covered statically and their resources are of shapes
    # the others exercise (the Identity vault, a runtime ARN)
    assert possible - emitted == {
        "ToolAuthOauth2Token", "ToolAuthApiKey", "ToolAuthVaultSecrets",
        "A2AInvokeMountedPeers",
    }


@pytest.mark.parametrize("filesystem", [
    {"s3_files": [{"access_point_arn": S3_FILES_AP, "mount_path": "/mnt/a"}]},
    {"efs": [{"access_point_arn": EFS_AP, "mount_path": "/mnt/e"}]},
])
def test_a_mounted_file_system_policy_is_inside_the_boundary(filesystem):
    document = agent_iam.fs_policy_document(_spec(filesystem=filesystem, network=NETWORK))
    assert document and document["Statement"]
    assert outside(document) == []


@pytest.mark.parametrize("code_evaluators", [False, True])
def test_the_evaluation_workers_extra_statements_are_inside_the_boundary(code_evaluators):
    statements = agent_iam.eval_worker_statements(
        CTX, code_evaluators=code_evaluators,
        results_mirror_prefix="/launchpad/evaluations" if code_evaluators else "")
    assert statements
    assert outside({"Statement": statements}) == []


@pytest.mark.parametrize("region", [REGION, "cn-north-1"])
def test_a_workspaces_three_service_roles_are_inside_the_boundary(region):
    bucket = f"launchpad-artifacts-{ACCOUNT}-{region}-{ENV}"
    repo = f"arn:{PARTITION}:ecr:{region}:{ACCOUNT}:repository/launchpad-agents-{ENV}"
    for document in (
        workspace_iam.execution_role_policy(ACCOUNT, region, bucket, repo),
        workspace_iam.gateway_role_policy(ACCOUNT, region),
        workspace_iam.codebuild_role_policy(ACCOUNT, region, bucket, repo,
                                            f"launchpad-agent-builder-{ENV}"),
    ):
        assert len(document["Statement"]) >= 4
        assert outside(document) == []


def test_the_policy_interceptors_role_and_the_gateways_invoke_grant_are_inside_the_boundary():
    ctx = WorkspaceContext(account_id=ACCOUNT, region=REGION)
    function = policy_interceptor.function_name()
    document = policy_interceptor.role_policy(ctx, bucket=BUCKET, gateway_id="gw-abc1234567",
                                              function=function)
    assert {s["Sid"] for s in document["Statement"]} >= {"ReadGatewayBundle", "OwnLogs",
                                                         "VpcNetworkInterfaces"}
    assert outside(document) == []
    # what `ensure_interceptor` and `policy_engines._grant_gateway_invoke` put on a gateway role
    invoke = {"Statement": [{"Sid": "InvokePolicyInterceptor", "Effect": "Allow",
                             "Action": "lambda:InvokeFunction",
                             "Resource": ctx.arn("lambda", f"function:{function}")}]}
    assert outside(invoke) == []


def test_a_code_evaluators_role_is_inside_the_boundary():
    ctx = WorkspaceContext(account_id=ACCOUNT, region=REGION)
    log_arn = ctx.arn("logs", "log-group:/aws/lambda/launchpad-evalfn-0123456789ab")
    document = {"Statement": [{"Effect": "Allow",
                               "Action": ["logs:CreateLogStream", "logs:PutLogEvents"],
                               "Resource": [log_arn, f"{log_arn}:*"]}]}
    assert outside(document) == []


def test_what_is_outside_the_boundary_is_reported_not_swallowed():
    """The other direction, so that an `outside(...) == []` above means something: the
    same builders, pointed at what the boundary excludes."""
    unsuffixed = f"launchpad-artifacts-{ACCOUNT}-{REGION}"   # a name without a suffix
    foreign = dataclasses.replace(CTX, artifacts_bucket=unsuffixed)
    leaks = outside(agent_iam.policy_document(
        _spec(skills=[f"s3://{unsuffixed}/skills/alpha/"]), foreign, agent_id=AGENT_ID))
    assert {sid for sid, _a, _r in leaks} >= {"SkillBundleObjects", "SkillBundleList"}
    other_env = dataclasses.replace(
        CTX, memory_domain_arn=f"arn:{PARTITION}:es:{REGION}:{ACCOUNT}:domain/lp-memory-"
                               f"{REGION}-zz")
    leaks = outside(agent_iam.policy_document(
        _spec(memory={"short_term": True, "long_term": True}), other_env, agent_id=AGENT_ID))
    assert {sid for sid, _a, _r in leaks} == {"MemorySearch", "MemoryRecordRead"}


# ---------------------------------------------------------------------------
# the boundary is what a CreateRole names
# ---------------------------------------------------------------------------


def test_the_back_end_derives_the_name_the_template_gives_the_policy():
    template = ev.load_template(STATE_TEMPLATE)
    scope = ev.template_scope(template, region=REGION, account=ACCOUNT, partition=PARTITION,
                              parameters={"EnvName": naming.current_env_name()})
    declared = ev.render(
        template["Resources"]["RoleBoundary"]["Properties"]["ManagedPolicyName"], scope)
    assert role_boundary.policy_name() == declared == f"launchpad-role-boundary-{ENV}"
    hub = WorkspaceContext(account_id=ACCOUNT, region=REGION)
    assert role_boundary.arn(hub) == f"arn:{PARTITION}:iam::{ACCOUNT}:policy/{declared}"
    # another region of the account: IAM is global, the same policy
    assert role_boundary.arn(WorkspaceContext(account_id=ACCOUNT, region="cn-north-1")) == (
        role_boundary.arn(hub))
    # and it is the ARN the host template's two conditions name
    host = ev.load_template()
    host_scope = ev.template_scope(host, region=REGION, account=ACCOUNT, partition=PARTITION,
                                   parameters={"EnvName": ENV})
    named = {
        c.values for s in ev.instance_role_statements(host, host_scope)
        for c in s.conditions if c.key == ev.PERMISSIONS_BOUNDARY
    }
    assert named == {(role_boundary.arn(hub),)}


def test_a_cross_account_workspace_names_no_boundary():
    """The hub acts there as the spoke account's role (`infra/spoke/…`): the policy does
    not exist in that account, and what that role may create is the spoke's to decide."""
    spoke = WorkspaceContext(
        account_id="999988887777", region=REGION,
        role_arn=f"arn:{PARTITION}:iam::999988887777:role/launchpad-workspace-role",
        external_id="x")
    assert role_boundary.arn(spoke) is None
    assert role_boundary.create_role_arguments(None) == {}
    assert role_boundary.create_role_arguments("") == {}
    assert role_boundary.create_role_arguments("arn:b") == {"PermissionsBoundary": "arn:b"}
    assert agent_iam.role_context(spoke).permissions_boundary == ""
    hub = WorkspaceContext(account_id=ACCOUNT, region=REGION)
    assert agent_iam.role_context(hub).permissions_boundary == role_boundary.arn(hub)


def test_every_create_role_in_the_product_code_names_the_boundary():
    """Four places make a role with the hub's credentials. A fifth that forgets the
    boundary would be denied by IAM on the host and pass every stubbed test."""
    creators = {}
    for path in APP.rglob("*.py"):
        if path.name == "role_boundary.py":  # the helper's own description of the call
            continue
        source = path.read_text(encoding="utf-8")
        for match in re.finditer(r"\biam\.create_role\b", source):
            # the call's argument list: up to the matching close of its statement
            tail = source[match.start():match.start() + 900]
            creators.setdefault(str(path.relative_to(APP)), []).append(
                "role_boundary.create_role_arguments(" in tail)
    assert sorted(creators) == [
        "evaluation/plan/assets.py", "services/agent_iam.py",
        "services/policy_interceptor.py", "services/workspace_iam.py",
    ]
    assert all(all(found) for found in creators.values()), creators


# ---------------------------------------------------------------------------
# a gateway somebody else made, governed from the console
# ---------------------------------------------------------------------------


def test_a_gateway_role_somebody_else_made_is_one_the_console_host_may_govern():
    """Attaching a policy engine to a gateway writes the interceptor's invoke grant into
    THAT gateway's role and hands the role to AgentCore again (`policy_engines.
    _grant_gateway_invoke`, `gateway_bootstrap.set_interceptor`). The host's role does both
    only for a gateway role of its environment, under the boundary — so whoever makes a
    gateway of their own with other credentials names its role `launchpad-gateway-role-
    <scenario>-<env>` and gives it the boundary, and what such a role usually holds
    (invoking the scenario's own function) is inside the boundary."""
    host = ev.load_template()
    scope = ev.template_scope(host, region=REGION, account=ACCOUNT, partition=PARTITION,
                              parameters={"EnvName": ENV})
    statements = ev.instance_role_statements(host, scope)
    boundary = role_boundary.arn(WorkspaceContext(account_id=ACCOUNT, region=REGION))
    role = f"arn:{PARTITION}:iam::{ACCOUNT}:role/launchpad-gateway-role-itsm-{ENV}"
    assert ev.evaluate(statements, "iam:PutRolePolicy", role,
                       context={ev.PERMISSIONS_BOUNDARY: boundary}).allowed
    assert ev.evaluate(statements, "iam:PassRole", role, context={
        ev.PASSED_TO_SERVICE: "bedrock-agentcore.amazonaws.com"}).allowed  # cn-lint: allow
    # a role named another way (launchpad-<scenario>-<env>-gateway) is not one of them
    former = f"arn:{PARTITION}:iam::{ACCOUNT}:role/launchpad-itsm-{ENV}-gateway"
    assert not ev.evaluate(statements, "iam:PutRolePolicy", former,
                           context={ev.PERMISSIONS_BOUNDARY: boundary}).allowed
    # what such a role holds: invoking its scenario's own Lambda
    function = f"arn:{PARTITION}:lambda:{REGION}:{ACCOUNT}:function:launchpad-itsm-{ENV}"
    assert outside({"Statement": [{"Effect": "Allow", "Action": "lambda:InvokeFunction",
                                   "Resource": function}]}) == []
