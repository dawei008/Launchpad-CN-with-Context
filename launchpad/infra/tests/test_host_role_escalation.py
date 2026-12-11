"""What the host's own role can turn into — and what it cannot.

The instance role of `infra/ec2/launchpad-cn-ec2.yaml` runs a product that makes IAM roles
and runs code under them (an Agent's runtime, a gateway, a Lambda, a build). Holding
"create a role, write its policy, pass it, run code under it" on `role/launchpad-*` is
holding everything: the role's own name begins with `launchpad-`, a new role's trust policy
is free text, and `cloudformation:*` on `*` changes any stack under the service role the
stack already has. These tests pin what the role holds instead:

* a role is made, and a policy written into it, only under the environment's permissions
  boundary — the host state stack's `launchpad-role-boundary-<env>`, which holds no action
  that makes or changes an identity, a stack, a function or a build;
* only the roles the back end makes, by name, for this environment; never the host's own
  role, never the boundary itself;
* a role is passed to AgentCore, Lambda and CodeBuild and to nothing else;
* no stack is changed, and no bucket outside this environment's is written, with the
  host's own credentials;
* the CDK bootstrap roles are named, for the pinned qualifier.

Every check evaluates the rendered policy the way IAM does (explicit deny, then allow,
with the three condition keys the statements use), so a statement that is merely PRESENT
but does not hold is a failure. `backend/tests/consistency/test_role_boundary.py` is the
other half: everything the back end writes into such a role fits inside the boundary.
"""

from __future__ import annotations

import fnmatch
import json
import re
from pathlib import Path

import aws_cdk as cdk
import pytest
import yaml
from aws_cdk.assertions import Template
from test_ec2_template import _CfnLoader, _load

from stacks.base_stack import LaunchpadBaseStack
from stacks.memory_domain_stack import DOMAIN_STACK_NAME, LaunchpadMemoryDomainStack
from stacks.memory_stack import LaunchpadMemoryStack

EC2 = Path(__file__).resolve().parents[1] / "ec2"
ENV = "t1"
ACCOUNT = "111122223333"
REGION = "cn-northwest-1"
OTHER_REGION = "cn-north-1"
PARTITION = "aws-cn"
STACK = f"launchpad-cn-ec2-{ENV}"
#: the bucket of a ledger backup, which no template makes: an environment that has one
#: keeps it until the operator clears it, and neither the host nor a role it makes
#: reaches it
LEDGER_BACKUP_BUCKET = f"launchpad-host-backup-{ACCOUNT}-{REGION}-{ENV}"
IAM = f"arn:{PARTITION}:iam::{ACCOUNT}"
BOUNDARY = f"{IAM}:policy/launchpad-role-boundary-{ENV}"
OWN_ROLE = f"{IAM}:role/launchpad-cn-ops-{REGION}-{ENV}"
VALUES = {
    "AWS::Partition": PARTITION, "AWS::AccountId": ACCOUNT, "AWS::Region": REGION,
    "AWS::StackName": STACK, "EnvName": ENV,
    "DataVolumeId": "vol-0123456789abcdef0",
    "ConsolePasswordParameter": "launchpad-console-password",
    # an operator's own parameter holding the model gateway's key (off unless a
    # deployment names one): here the name another environment's copy has
    "ModelKeyParameter": "launchpad-litellm-t2-api-key",
    "CodeBucket": f"lpcoa-{ENV}-artifacts-{ACCOUNT}-{REGION}",
    "EntryCaCertificateParameter": f"/xp/{ENV}/entry/ca-certificate",
    # the interceptor's network: the two private subnets the stack is given, and what
    # `!Ref` gives for the security group it makes there
    "PrivateSubnetIds": "subnet-0aaaaaaaaaaaaaaaa,subnet-0bbbbbbbbbbbbbbbb",
    "PolicyInterceptorSecurityGroup": "sg-0cccccccccccccccc",
}
#: the template's conditions as a production environment has them: unified sign-in on
CONDITIONS = {"HasEnvName": True, "UseUnifiedSignIn": True, "HasModelKeyParameter": False}
#: the stack's own managed policies on the role (the same list as test_ec2_template's)
ROLE_MANAGED_POLICIES = ("HostRoleMakesRoles", "HostRoleRunsCode")
#: the part of the SSM agent's AWS-managed policy that matters here: it reads EVERY parameter
SSM_CORE = {"Sid": "AmazonSSMManagedInstanceCore", "Effect": "Allow",
            "Action": ["ssm:GetParameter", "ssm:GetParameters"], "Resource": "*"}
#: one role of every kind the back end makes with the host's credentials
HOST_MADE = {
    "an Agent's execution role": f"{IAM}:role/launchpad-agent-support-desk-0123abcd-{ENV}",
    "a workspace's execution role":
        f"{IAM}:role/launchpad-agent-execution-role-{OTHER_REGION}-{ENV}",
    "a workspace's gateway role": f"{IAM}:role/launchpad-gateway-role-{OTHER_REGION}-{ENV}",
    "the hub's gateway role": f"{IAM}:role/launchpad-gateway-role-{REGION}-{ENV}",
    "a workspace's build role": f"{IAM}:role/launchpad-codebuild-role-{OTHER_REGION}-{ENV}",
    "the policy interceptor's role": f"{IAM}:role/launchpad-policy-interceptor-{ENV}",
    "a code evaluator's role": f"{IAM}:role/launchpad-evalfn-0123456789ab-role",
}
#: roles in the account the host has no business writing, each for its own reason
NOT_THE_HOSTS = {
    "the host's own role": OWN_ROLE,
    "the memory administrator (it is this host's way into OpenSearch)":
        f"{IAM}:role/launchpad-memory-admin-{REGION}-{ENV}",
    "the memory extractor (made by the CDK stack)":
        f"{IAM}:role/launchpad-memory-extractor-{REGION}-{ENV}",
    "a role of the CDK stack with a generated name":
        f"{IAM}:role/launchpad-base-{ENV}-AgentBuilderRoleABCD1234",
    "the frozen default environment's agent role": f"{IAM}:role/launchpad-agent-demo-0123abcd",
    "another environment's agent role": f"{IAM}:role/launchpad-agent-demo-0123abcd-t2",
    "the frozen default environment's gateway role": f"{IAM}:role/launchpad-gateway-role-{REGION}",
    "the CDK bootstrap's execution role":
        f"{IAM}:role/cdk-hnb659fds-cfn-exec-role-{ACCOUNT}-{REGION}",
    "a role of another product": f"{IAM}:role/otherproduct-x1-serve",
    "any new name of the host's choosing": f"{IAM}:role/launchpad-anything-{ENV}",
}
PASSED_TO = ("bedrock-agentcore", "lambda", "codebuild")
SERVICE_SUFFIXES = ("amazonaws.com", "amazonaws.com.cn")  # cn-lint: allow — service principals
ROLE_WRITES = (
    "iam:PutRolePolicy", "iam:DeleteRolePolicy", "iam:AttachRolePolicy", "iam:DetachRolePolicy",
    "iam:UpdateAssumeRolePolicy", "iam:UpdateRole", "iam:TagRole", "iam:UntagRole",
    "iam:DeleteRole", "iam:PutRolePermissionsBoundary", "iam:DeleteRolePermissionsBoundary",
)


# ---------------------------------------------------------------------------
# rendering and evaluating (the subset these statements use)
# ---------------------------------------------------------------------------


def _sub(text: str) -> str:
    return re.sub(r"\$\{([^}]+)\}", lambda m: VALUES[m.group(1)], text)


def _render(node, conditions: dict):
    if isinstance(node, list):
        out = [_render(item, conditions) for item in node]
        return [item for item in out if item is not None]
    if not isinstance(node, dict):
        return node
    if set(node) == {"Fn::Sub"}:
        return _sub(node["Fn::Sub"])
    if set(node) == {"Ref"}:
        return None if node["Ref"] == "AWS::NoValue" else VALUES[node["Ref"]]
    if set(node) == {"Fn::If"}:
        name, when_true, when_false = node["Fn::If"]
        return _render(when_true if conditions[name] else when_false, conditions)
    if set(node) == {"Fn::Split"}:
        separator, text = node["Fn::Split"]
        return _render(text, conditions).split(separator)
    return {key: _render(value, conditions) for key, value in node.items()}


def _as_list(value) -> list:
    return value if isinstance(value, list) else [value]


def host_statements(**conditions: bool) -> list[dict]:
    """Every statement the template itself puts on the instance role, rendered for
    environment t1: the inline policy `launchpad-bootstrap`, the stack's two managed
    policies (`HostRoleMakesRoles`, `HostRoleRunsCode`) and, last, the SSM agent's managed
    policy as far as it matters here. `conditions` overrides `CONDITIONS`. (The optional
    `AWS::IAM::Policy` resources hold reads of named secrets, parameters and functions only;
    `test_the_optional_policies_hold_named_reads_only` pins that.)"""
    resources = _load()["Resources"]
    role = resources["InstanceRole"]["Properties"]
    attached = [m["Ref"] for m in role["ManagedPolicyArns"] if set(m) == {"Ref"}]
    assert tuple(attached) == ROLE_MANAGED_POLICIES, attached
    [policy] = role["Policies"]
    documents = [policy["PolicyDocument"]]
    documents += [resources[name]["Properties"]["PolicyDocument"] for name in attached]
    chosen = {**CONDITIONS, **conditions}
    statements = [s for document in documents for s in _render(document["Statement"], chosen)]
    return [*statements, SSM_CORE]


def _glob(pattern: str, value: str, *, fold: bool = False) -> bool:
    if fold:
        pattern, value = pattern.lower(), value.lower()
    return fnmatch.fnmatchcase(value, pattern.replace("[", "[[]"))


def _condition_holds(block: dict, context: dict) -> bool:
    """`context` holds the request's and the resource's condition values; a key the
    request does not carry fails a positive operator, as in IAM."""
    for operator, entries in block.items():
        for key, wanted in entries.items():
            wanted = [str(w) for w in _as_list(wanted)]
            if operator == "ForAllValues:StringEquals":
                if not all(v in wanted for v in context.get(key, ())):
                    return False
                continue
            if operator == "ForAnyValue:StringEquals":
                # some value of the request's set is a listed one; no key, no match
                if not any(v in wanted for v in context.get(key, ())):
                    return False
                continue
            if operator == "ForAnyValue:StringNotEquals":
                # some value of the request is none of the listed ones; a request that
                # does not carry the key matches nothing
                if not any(v not in wanted for v in context.get(key, ())):
                    return False
                continue
            if operator == "Null":
                if (key not in context) != (wanted == ["true"]):
                    return False
                continue
            assert operator in ("StringEquals", "StringLike"), operator
            if key not in context:
                return False
            have = str(context[key])
            if operator == "StringEquals" and have not in wanted:
                return False
            if operator == "StringLike" and not any(_glob(w, have) for w in wanted):
                return False
    return True


def decide(action: str, resource: str, statements: list[dict] | None = None, **context) -> str:
    """"allow:<Sid>", "deny:<Sid>" or "" (implicit deny) — IAM's order. Condition keys are
    passed with `_` for every character a keyword cannot hold, e.g.
    `iam_PermissionsBoundary=…`, `iam_PassedToService=…`."""
    keys = {"iam_PermissionsBoundary": "iam:PermissionsBoundary",
            "iam_PassedToService": "iam:PassedToService",
            "kms_use": "kms:EncryptionContext:lp:use",
            "kms_aliases": "kms:ResourceAliases"}
    ctx = {keys.get(k, k): v for k, v in context.items()}

    def on_resource(statement: dict) -> bool:
        if "NotResource" in statement:
            return not any(_glob(r, resource) for r in _as_list(statement["NotResource"]))
        return any(_glob(r, resource) for r in _as_list(statement["Resource"]))

    matching = [
        s for s in (host_statements() if statements is None else statements)
        if any(_glob(a, action, fold=True) for a in _as_list(s["Action"]))
        and on_resource(s)
        and _condition_holds(s.get("Condition") or {}, ctx)
    ]
    for effect in ("Deny", "Allow"):
        for statement in matching:
            if statement["Effect"] == effect:
                return f"{effect.lower()}:{statement['Sid']}"
    return ""


def allowed(action: str, resource: str, **context) -> bool:
    return decide(action, resource, **context).startswith("allow:")


def _allows(statements: list[dict]) -> list[dict]:
    return [s for s in statements if s["Effect"] == "Allow"]


def test_the_evaluator_orders_deny_before_allow_and_fails_a_missing_condition_key():
    statements = [
        {"Sid": "A", "Effect": "Allow", "Action": "iam:CreateRole", "Resource": "arn:x:role/a-*",
         "Condition": {"StringEquals": {"iam:PermissionsBoundary": "arn:x:policy/b"}}},
        {"Sid": "D", "Effect": "Deny", "Action": "iam:*", "Resource": "arn:x:role/a-own"},
    ]
    assert decide("iam:CreateRole", "arn:x:role/a-1", statements,
                  iam_PermissionsBoundary="arn:x:policy/b") == "allow:A"
    assert decide("iam:createrole", "arn:x:role/a-1", statements,
                  iam_PermissionsBoundary="arn:x:policy/b") == "allow:A"
    assert decide("iam:CreateRole", "arn:x:role/a-1", statements) == ""
    assert decide("iam:CreateRole", "arn:x:role/a-1", statements,
                  iam_PermissionsBoundary="arn:x:policy/other") == ""
    assert decide("iam:CreateRole", "arn:x:role/a-own", statements,
                  iam_PermissionsBoundary="arn:x:policy/b") == "deny:D"
    assert decide("iam:CreateRole", "arn:x:role/A-1", statements,
                  iam_PermissionsBoundary="arn:x:policy/b") == ""  # resources keep their case


# ---------------------------------------------------------------------------
# the host's own role, and roles that are not the host's
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("action", ROLE_WRITES + ("iam:CreateRole", "iam:PassRole"))
def test_the_host_cannot_change_or_hand_out_its_own_role(action):
    """Its name begins with `launchpad-` like everything else here, and a grant by that
    prefix would be enough: `iam:AttachRolePolicy` with AdministratorAccess on itself is one
    call."""
    for context in ({}, {"iam_PermissionsBoundary": BOUNDARY},
                    {"iam_PassedToService": "lambda.amazonaws.com"},  # cn-lint: allow
                    {"iam:ResourceTag/launchpad:agent-id": "x",
                     "iam:ResourceTag/launchpad:workspace": "x",
                     "iam_PermissionsBoundary": BOUNDARY}):
        assert not allowed(action, OWN_ROLE, **context), (action, context)
    # and it is refused by name, not only by the absence of a grant
    own = {a for s in host_statements() if s["Sid"] == "IamOwnRoleIsNotTheHosts"
           for a in s["Action"]}
    assert own == set(ROLE_WRITES).difference(
        ("iam:PutRolePermissionsBoundary", "iam:DeleteRolePermissionsBoundary"))
    assert decide("iam:PutRolePolicy", OWN_ROLE,
                  iam_PermissionsBoundary=BOUNDARY) == "deny:IamOwnRoleIsNotTheHosts"


@pytest.mark.parametrize("what", sorted(NOT_THE_HOSTS))
def test_a_role_the_host_does_not_make_is_not_written_created_or_passed(what):
    role = NOT_THE_HOSTS[what]
    every_condition = {
        "iam_PermissionsBoundary": BOUNDARY,
        "iam_PassedToService": "bedrock-agentcore.amazonaws.com",  # cn-lint: allow
        "iam:ResourceTag/launchpad:agent-id": "x", "iam:ResourceTag/launchpad:workspace": "x",
    }
    for action in ROLE_WRITES + ("iam:CreateRole", "iam:PassRole"):
        assert not allowed(action, role, **every_condition), (what, action)


# ---------------------------------------------------------------------------
# the roles the host does make
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("what", sorted(HOST_MADE))
def test_a_role_is_created_only_with_this_environments_boundary(what):
    role = HOST_MADE[what]
    assert decide("iam:CreateRole", role,
                  iam_PermissionsBoundary=BOUNDARY) == "allow:IamCreateBoundedRoles"
    assert not allowed("iam:CreateRole", role)  # no boundary in the request
    for other in (f"{IAM}:policy/launchpad-role-boundary-t2",
                  f"{IAM}:policy/launchpad-role-boundary",
                  f"arn:{PARTITION}:iam::aws:policy/AdministratorAccess",
                  f"{IAM}:policy/launchpad-role-boundary-{ENV}-wider"):
        assert not allowed("iam:CreateRole", role, iam_PermissionsBoundary=other), other


@pytest.mark.parametrize("what", sorted(HOST_MADE))
@pytest.mark.parametrize("action", ["iam:PutRolePolicy", "iam:DeleteRolePolicy"])
def test_a_policy_is_written_only_into_a_role_that_carries_the_boundary(what, action):
    """`iam:PermissionsBoundary` on these two actions is the boundary the ROLE has: a role
    of one of these names that has none (made by hand, or in an environment whose roles
    have no permissions boundary) takes
    no policy from this host until an administrator attaches the boundary."""
    role = HOST_MADE[what]
    assert decide(action, role,
                  iam_PermissionsBoundary=BOUNDARY) == "allow:IamWriteBoundedRolePolicies"
    assert not allowed(action, role)
    assert not allowed(action, role,
                       iam_PermissionsBoundary=f"{IAM}:policy/launchpad-role-boundary-t2")


def test_no_managed_policy_is_attached_and_the_boundary_is_never_moved():
    """Attaching `AdministratorAccess` needs no policy document; nothing in the back end
    attaches a managed policy, so the action is not granted at all. Changing or removing
    a role's boundary is denied by name on every role."""
    for role in (*HOST_MADE.values(), *NOT_THE_HOSTS.values()):
        for action in ("iam:AttachRolePolicy", "iam:DetachRolePolicy"):
            assert not allowed(action, role, iam_PermissionsBoundary=BOUNDARY), (action, role)
        for action in ("iam:PutRolePermissionsBoundary", "iam:DeleteRolePermissionsBoundary"):
            verdict = decide(action, role, iam_PermissionsBoundary=BOUNDARY)
            assert verdict == "deny:IamBoundaryStaysOn", (action, role, verdict)


@pytest.mark.parametrize("action", ["iam:CreatePolicyVersion", "iam:DeletePolicyVersion",
                                    "iam:SetDefaultPolicyVersion", "iam:DeletePolicy"])
def test_the_boundary_policy_is_not_the_hosts_to_rewrite(action):
    assert decide(action, BOUNDARY) == "deny:IamBoundaryIsNotTheHosts"
    # and no statement grants a write on any managed policy
    for statement in _allows(host_statements()):
        for granted in _as_list(statement["Action"]):
            assert not _glob(granted, action, fold=True), (statement["Sid"], granted)


@pytest.mark.parametrize("what", sorted(HOST_MADE))
def test_a_role_is_passed_to_the_services_that_run_under_it_and_to_no_other(what):
    role = HOST_MADE[what]
    for service in PASSED_TO:
        for suffix in SERVICE_SUFFIXES:
            assert decide("iam:PassRole", role, iam_PassedToService=f"{service}.{suffix}") \
                == "allow:IamPassHostMadeRoles", (service, suffix)
    assert not allowed("iam:PassRole", role)  # a call that names no service
    for service in ("ec2", "cloudformation", "ecs-tasks", "glue", "sagemaker", "ssm",
                    "states", "events", "scheduler", "logs", "firehose"):
        for suffix in SERVICE_SUFFIXES:
            assert not allowed("iam:PassRole", role,
                               iam_PassedToService=f"{service}.{suffix}"), service


def test_the_statements_that_write_roles_name_the_same_roles_for_this_environment():
    by_sid = {s["Sid"]: s for s in _load()["Resources"]["HostRoleMakesRoles"]["Properties"]
              ["PolicyDocument"]["Statement"]}
    sids = ("IamCreateBoundedRoles", "IamWriteBoundedRolePolicies",
            "IamTagHostMadeRoles", "IamPassHostMadeRoles")
    names = [[r["Fn::Sub"].rsplit(":", 1)[-1] for r in by_sid[sid]["Resource"]] for sid in sids]
    assert names[0] == names[1] == names[2] == names[3] == [
        "role/launchpad-agent-*-${EnvName}",
        "role/launchpad-gateway-role-*-${EnvName}",
        "role/launchpad-codebuild-role-*-${EnvName}",
        "role/launchpad-policy-interceptor-${EnvName}",
        # a code evaluator's names carry the operation id, not the environment
        "role/launchpad-evalfn-*",
    ]
    boundary = {"Fn::Sub": "arn:${AWS::Partition}:iam::${AWS::AccountId}:policy/"
                           "launchpad-role-boundary-${EnvName}"}
    for sid in sids[:2]:
        assert by_sid[sid]["Condition"] == {"StringEquals": {"iam:PermissionsBoundary": boundary}}
    # creating, writing a policy, deleting: all three under the boundary
    assert by_sid["IamCreateBoundedRoles"]["Action"] == "iam:CreateRole"
    assert by_sid["IamWriteBoundedRolePolicies"]["Action"] == [
        "iam:PutRolePolicy", "iam:DeleteRolePolicy", "iam:DeleteRole"]
    # tagging and passing are the two for which IAM has no boundary condition
    assert by_sid["IamTagHostMadeRoles"]["Action"] == "iam:TagRole"
    assert "Condition" not in by_sid["IamTagHostMadeRoles"]
    assert set(by_sid["IamPassHostMadeRoles"]["Condition"]["StringEquals"]) == {
        "iam:PassedToService"}
    # no customer managed policy is the host's to rewrite: the boundary, and the two
    # managed policies this role is made of
    assert by_sid["IamBoundaryIsNotTheHosts"]["Resource"] == [
        {"Fn::Sub": "arn:${AWS::Partition}:iam::${AWS::AccountId}:policy/*"}]


@pytest.mark.parametrize("what", ["an Agent's execution role", "a workspace's execution role",
                                  "a workspace's gateway role", "a workspace's build role"])
def test_a_role_is_deleted_and_re_trusted_only_while_it_carries_the_boundary(what):
    """`iam:PermissionsBoundary` is a condition key of `DeleteRole` and
    `UpdateAssumeRolePolicy` too (Service Authorization Reference, IAM). The two tags the
    trust refresh also asks for are tags this host can put on a
    role of these names itself; the boundary it cannot attach. So a role of one of the
    names WITHOUT the boundary — made by hand, or in an environment whose roles have none — is not
    re-trusted to this host (which would be its whole permissions) and not deleted."""
    role = HOST_MADE[what]
    tags = {"iam:ResourceTag/launchpad:agent-id": "x", "iam:ResourceTag/launchpad:workspace": "x"}
    for action in ("iam:UpdateAssumeRolePolicy", "iam:DeleteRole"):
        assert allowed(action, role, **tags, iam_PermissionsBoundary=BOUNDARY), action
        assert not allowed(action, role, **tags), action
        assert not allowed(action, role, **tags, iam_PermissionsBoundary=(
            f"{IAM}:policy/launchpad-role-boundary-t2")), action
    # the tag is still asked for: the boundary alone does not re-trust a role
    assert not allowed("iam:UpdateAssumeRolePolicy", role, iam_PermissionsBoundary=BOUNDARY)


def test_what_is_left_on_iam_is_what_the_back_end_calls():
    """Every IAM action an Allow statement grants, against the calls in the product code
    (`workspace_iam`, `agent_iam`, `policy_interceptor`, `policy_engines`,
    `evaluation/plan/assets`, `memory_bootstrap`). An action nothing calls is not granted:
    no instance-profile action, no managed-policy attachment."""
    granted = {a for s in _allows(host_statements()) for a in _as_list(s["Action"])
               if a.lower().startswith("iam:")}
    assert granted == {
        "iam:GetRole", "iam:GetRolePolicy", "iam:ListRolePolicies",
        "iam:ListAttachedRolePolicies", "iam:ListRoleTags",
        "iam:CreateRole", "iam:PutRolePolicy", "iam:DeleteRolePolicy",
        "iam:TagRole", "iam:DeleteRole", "iam:PassRole",
        "iam:UpdateAssumeRolePolicy", "iam:CreateServiceLinkedRole",
    }
    text = json.dumps(_allows(host_statements()))
    for gone in ("InstanceProfile", "instance-profile", "AttachRolePolicy", "DetachRolePolicy",
                 '"iam:*"', "iam:Create*", "iam:Put*"):
        assert gone not in text, gone


# ---------------------------------------------------------------------------
# stacks, buckets and the CDK bootstrap roles
# ---------------------------------------------------------------------------


def test_the_host_changes_no_stack_with_its_own_credentials():
    """A stack that has a service role is changed UNDER that role by whoever may update
    it — CloudFormation does not ask for iam:PassRole again — and every CDK-deployed stack
    of the account has the bootstrap's execution role. So `cloudformation:UpdateStack` on
    `*` is that role's permissions. What the host holds: reading stacks, and the one signal the
    host's own stack waits for."""
    granted = {(a, r) for s in _allows(host_statements()) for a in _as_list(s["Action"])
               for r in _as_list(s["Resource"]) if a.lower().startswith("cloudformation:")}
    own_stack = f"arn:{PARTITION}:cloudformation:{REGION}:{ACCOUNT}:stack/{STACK}/*"
    assert granted == {("cloudformation:DescribeStacks", "*"),
                       ("cloudformation:SignalResource", own_stack)}
    cdk_stack = f"arn:{PARTITION}:cloudformation:{REGION}:{ACCOUNT}:stack/launchpad-base-{ENV}/x"
    other = f"arn:{PARTITION}:cloudformation:{REGION}:{ACCOUNT}:stack/otherproduct-x1-serve/x"
    for action in ("cloudformation:UpdateStack", "cloudformation:CreateStack",
                   "cloudformation:CreateChangeSet", "cloudformation:ExecuteChangeSet",
                   "cloudformation:DeleteStack", "cloudformation:SetStackPolicy",
                   "cloudformation:UpdateTerminationProtection", "cloudformation:SignalResource"):
        for stack in (cdk_stack, other):
            assert not allowed(action, stack), (action, stack)
    host_stack = own_stack[:-1] + "11111111-2222"
    assert allowed("cloudformation:SignalResource", host_stack)
    assert not allowed("cloudformation:UpdateStack", host_stack)
    assert not allowed("cloudformation:UpdateTerminationProtection", host_stack)
    # the signal the first boot sends names this stack and no other
    assert 'aws cloudformation signal-resource --stack-name "$LAUNCHPAD_BOOT_STACK_NAME"' in (
        EC2 / "bootstrap-host.sh").read_text(encoding="utf-8")


def test_the_host_writes_this_environments_buckets_and_no_other():
    def s3(name: str) -> str:
        return f"arn:{PARTITION}:s3:::{name}"

    own = [f"launchpad-artifacts-{ACCOUNT}-{REGION}-{ENV}",
           f"launchpad-artifacts-{ACCOUNT}-{OTHER_REGION}-{ENV}"]
    for bucket in own:
        for action in ("s3:CreateBucket", "s3:PutBucketPolicy", "s3:ListBucket"):
            assert allowed(action, s3(bucket)), (action, bucket)
        for action in ("s3:GetObject", "s3:PutObject", "s3:DeleteObject"):
            assert allowed(action, s3(bucket) + "/some/key"), (action, bucket)
    foreign = {
        "the CDK bootstrap's asset bucket": f"cdk-hnb659fds-assets-{ACCOUNT}-{REGION}",
        "the bucket the operator uploads this template to": f"launchpad-cn-release-{ACCOUNT}",
        "another environment's artifacts": f"launchpad-artifacts-{ACCOUNT}-{REGION}-t2",
        "the frozen default environment's artifacts": f"launchpad-artifacts-{ACCOUNT}-{REGION}",
        "a ledger backup bucket named for this environment": LEDGER_BACKUP_BUCKET,
        "a ledger backup bucket named for another environment":
            f"launchpad-host-backup-{ACCOUNT}-{REGION}-t2",
        "another product's bucket": f"otherproduct-x1-data-{ACCOUNT}",
        "a bucket that is launchpad's by name only": f"launchpad-cn-other-{ACCOUNT}",
        "the audit trail's bucket": f"aws-cloudtrail-logs-{ACCOUNT}",
    }
    for what, bucket in foreign.items():
        for action in ("s3:PutBucketPolicy", "s3:DeleteBucket", "s3:ListBucket"):
            assert not allowed(action, s3(bucket)), (what, action)
        for action in ("s3:GetObject", "s3:PutObject", "s3:DeleteObject"):
            assert not allowed(action, s3(bucket) + "/some/key"), (what, action)
    # recordings are staged under the artifacts bucket's own prefix (deploy.md §8.8)
    assert allowed("s3:GetObject", s3(own[0]) + "/videos/agents/20261017/a.mp4")
    # the one statement on "*" lists bucket names (the workspace bootstrap's access probe)
    wide = [(s["Sid"], _as_list(s["Action"])) for s in _allows(host_statements())
            if "*" in _as_list(s["Resource"])
            and any(a.lower().startswith("s3:") for a in _as_list(s["Action"]))]
    assert wide == [("BucketNames", ["s3:ListAllMyBuckets"])]


def test_the_host_reads_its_code_bundles_and_nothing_else_of_the_artifact_bucket():
    """The host's code is a git bundle in the environment's artifact bucket (the build
    host's). The role reads that prefix: it does not write a bundle (it would be choosing
    its own next version), list the bucket, or read what else is kept there — the build
    inputs and the build host's scripts."""
    def s3(name: str) -> str:
        return f"arn:{PARTITION}:s3:::{name}"

    bucket = s3(VALUES["CodeBucket"])
    commit = "0123456789abcdef0123456789abcdef01234567"
    for key in (f"bundles/{commit}.bundle", f"bundles/{commit}.bundle.sha256"):
        assert allowed("s3:GetObject", f"{bucket}/{key}"), key
        for action in ("s3:PutObject", "s3:DeleteObject"):
            assert not allowed(action, f"{bucket}/{key}"), (action, key)
    for key in ("build-inputs/ontop/ontop-cli-5.5.0.zip", "host/fetch-bundle.sh", "bundles"):
        assert not allowed("s3:GetObject", f"{bucket}/{key}"), key
    for action in ("s3:ListBucket", "s3:PutBucketPolicy", "s3:DeleteBucket"):
        assert not allowed(action, bucket), action
    # another environment's artifact bucket is not this host's to read
    assert not allowed(
        "s3:GetObject", s3(f"lpcoa-t2-artifacts-{ACCOUNT}-{REGION}") + f"/bundles/{commit}.bundle")


def test_the_cdk_bootstrap_roles_are_named_and_the_execution_role_is_not_among_them():
    """`role/cdk-*` is every role of every CDK bootstrap in the account. The grant names the
    four the CLI assumes, for the qualifier `infra/ec2/cdk-cli.sh` pins, in this region; the
    execution role is assumed by CloudFormation alone. What those four can do is the
    bootstrap's own business and is said in the statement's comment — this template cannot
    narrow it."""
    assume = [(s["Sid"], r) for s in _allows(host_statements())
              if "sts:AssumeRole" in _as_list(s["Action"]) for r in _as_list(s["Resource"])]
    cdk_roles = [r for sid, r in assume if sid == "CdkAssumeBootstrapRoles"]
    assert cdk_roles == [
        f"{IAM}:role/cdk-hnb659fds-{kind}-role-{ACCOUNT}-{REGION}"
        for kind in ("deploy", "file-publishing", "image-publishing", "lookup")
    ]
    assert all("*" not in r for r in cdk_roles)
    assert {sid for sid, _ in assume} == {"CdkAssumeBootstrapRoles", "MemoryAdminAssume"}
    # the one other role: this environment's memory administrator, by name. That role
    # trusts the whole account, so `launchpad-memory-admin-*` would be every environment's.
    assert [r for sid, r in assume if sid == "MemoryAdminAssume"] == [
        f"{IAM}:role/launchpad-memory-admin-{REGION}-{ENV}"]
    for role in (f"{IAM}:role/launchpad-memory-admin-{REGION}-t2",
                 f"{IAM}:role/launchpad-memory-admin-{REGION}",
                 f"{IAM}:role/launchpad-memory-admin-{OTHER_REGION}-{ENV}",
                 f"{IAM}:role/launchpad-memory-admin-{REGION}-{ENV}-x"):
        assert not allowed("sts:AssumeRole", role), role
    assert all("*" not in r for _sid, r in assume)


def test_the_memory_administrator_grant_stays_in_the_roles_inline_policy():
    """Before the memory domain stack exists nothing can be assumed, so the first boot's
    precondition reads the grant instead: `memory_bootstrap._inline_statements` lists the
    role's INLINE policies (`iam:ListRolePolicies` / `GetRolePolicy`) and nothing else.
    Moved into one of the two managed policies — where a statement goes when the inline
    document runs out of room — the grant would still work and the precondition would
    report it missing, stopping `--with-cdk` on every host."""
    resources = _load()["Resources"]
    [inline] = [p["PolicyDocument"]["Statement"]
                for p in resources["InstanceRole"]["Properties"]["Policies"]
                if p["PolicyName"] == "launchpad-bootstrap"]
    assert [s["Sid"] for s in inline if s.get("Sid") == "MemoryAdminAssume"] == [
        "MemoryAdminAssume"]
    elsewhere = [
        (name, s.get("Sid"))
        for name, resource in resources.items()
        if resource["Type"] in ("AWS::IAM::ManagedPolicy", "AWS::IAM::Policy")
        for s in _as_list(resource["Properties"]["PolicyDocument"]["Statement"])
        if "launchpad-memory-admin" in json.dumps(s)
    ]
    assert elsewhere == []
    # and the reader really is inline-only: if it learns to read attached policies, this
    # test's reason goes with it
    reader = (EC2.parents[1] / "backend/app/services/memory_bootstrap.py").read_text(
        encoding="utf-8")
    body = reader[reader.index("def _inline_statements("):reader.index(
        "def check_memory_admin_assume(")]
    assert "list_role_policies" in body and "list_attached_role_policies" not in body
    for role in (f"{IAM}:role/cdk-hnb659fds-cfn-exec-role-{ACCOUNT}-{REGION}",
                 f"{IAM}:role/cdk-hnb659fds-deploy-role-{ACCOUNT}-{OTHER_REGION}",
                 f"{IAM}:role/cdk-other1234-deploy-role-{ACCOUNT}-{REGION}",
                 *HOST_MADE.values(), OWN_ROLE):
        assert not allowed("sts:AssumeRole", role), role
    comment = (EC2 / "launchpad-cn-ec2.yaml").read_text(encoding="utf-8")
    assert "--cloudformation-execution-policies" in comment


def test_no_statement_of_the_scoped_role_grants_a_whole_service_on_everything_new():
    """The statements that name `*` as their resource, pinned: a new one, or a
    wider action on an old one, is a decision and shows up here. (`logs:*` and
    `bedrock-agentcore:*` on `*` are the two that reach beyond this product; deploy.md §14.3
    lists them.)"""
    wide = {s["Sid"]: sorted(_as_list(s["Action"])) for s in _allows(host_statements())
            if "*" in _as_list(s["Resource"])}
    assert wide == {
        "StackOutputsRead": ["cloudformation:DescribeStacks"],
        "BucketNames": ["s3:ListAllMyBuckets"],
        "Ec2DescribeForPolicyInterceptorVpc": [
            "ec2:DescribeSecurityGroups", "ec2:DescribeSubnets", "ec2:DescribeVpcs",
            "ec2:GetSecurityGroupsForVpc"],
        "EcrAuthToken": ["ecr:GetAuthorizationToken"],
        "AgentCoreControlPlane": ["bedrock-agentcore:*"],
        "ObservabilityForBootstrap": [
            "application-signals:StartDiscovery", "logs:*", "xray:GetIndexingRules",
            "xray:GetTraceSegmentDestination", "xray:UpdateIndexingRule",
            "xray:UpdateTraceSegmentDestination"],
        "DataVolumeRead": ["ec2:DescribeVolumes"],
        # the SSM agent's AWS-managed policy: every parameter — which is what
        # SsmReadsNoOtherParameter takes back (below)
        "AmazonSSMManagedInstanceCore": ["ssm:GetParameter", "ssm:GetParameters"],
    }
    for statement in _allows(host_statements()):
        assert "*" not in _as_list(statement["Action"]), statement["Sid"]
        assert "NotAction" not in statement and "NotResource" not in statement


# ---------------------------------------------------------------------------
# another environment's code, images, builds and queue
# ---------------------------------------------------------------------------


def test_the_function_the_images_the_builds_and_the_queue_are_this_environments():
    """Updating a function's code asks for no role and no condition; a build started with
    its own commands runs under the PROJECT's role. With `launchpad-policy-interceptor*`,
    `repository/launchpad-*`, `project/launchpad-*` and `launchpad-memory-extract-*` the
    host of one environment could replace the code that decides another environment's tool
    calls, run commands under its build role, push its images and write to its queue.
    Every one of those names ends in its environment."""
    arn = f"arn:{PARTITION}"
    here = f"{REGION}:{ACCOUNT}"
    own = [
        ("lambda:UpdateFunctionCode",
         f"{arn}:lambda:{here}:function:launchpad-policy-interceptor-{ENV}"),
        ("lambda:GetFunctionConfiguration",
         f"{arn}:lambda:{here}:function:launchpad-policy-interceptor-{ENV}:3"),
        ("ecr:PutImage", f"{arn}:ecr:{here}:repository/launchpad-agents-{ENV}"),
        ("codebuild:StartBuild", f"{arn}:codebuild:{here}:project/launchpad-agent-builder-{ENV}"),
        ("sqs:SendMessage", f"{arn}:sqs:{here}:launchpad-memory-extract-{REGION}-{ENV}"),
    ]
    for action, resource in own:
        assert allowed(action, resource), (action, resource)
        for other in ("t2", "t1x"):
            foreign = resource.replace(f"-{ENV}", f"-{other}")
            assert not allowed(action, foreign), (action, foreign)
        # ... nor the name without a suffix
        assert not allowed(action, resource.replace(f"-{ENV}", "")), action
    # the interceptor's dead-letter queue and everything else on the queue stay out
    assert not allowed("sqs:ReceiveMessage", own[-1][1])


# ---------------------------------------------------------------------------
# where a function of the host's is attached to the network
# ---------------------------------------------------------------------------

_FUNCTION = f"arn:{PARTITION}:lambda:{REGION}:{ACCOUNT}:function"
INTERCEPTOR = f"{_FUNCTION}:launchpad-policy-interceptor-{ENV}"
EVALUATOR = f"{_FUNCTION}:launchpad-evalfn-0123456789ab"
ITS_SUBNETS = VALUES["PrivateSubnetIds"].split(",")
ITS_GROUP = [VALUES["PolicyInterceptorSecurityGroup"]]


def _vpc(subnets, groups, vpc="vpc-0dddddddddddddddd") -> dict:
    return {"lambda:VpcIds": vpc, "lambda:SubnetIds": subnets, "lambda:SecurityGroupIds": groups}


@pytest.mark.parametrize("action", ["lambda:CreateFunction", "lambda:UpdateFunctionConfiguration"])
def test_the_interceptor_is_attached_to_the_network_this_stack_names_and_no_other(action):
    """`VpcConfig` is the caller's to choose: any subnet and any security group of the
    account — for instance the one another product's database admits. The host's function
    goes into the two private subnets its stack was given (`PrivateSubnetIds`) and behind
    the security group that stack made; the conditions are Lambda's
    `lambda:SubnetIds` / `lambda:SecurityGroupIds`."""
    assert allowed(action, INTERCEPTOR, **_vpc(ITS_SUBNETS, ITS_GROUP))
    assert allowed(action, INTERCEPTOR, **_vpc(ITS_SUBNETS[:1], ITS_GROUP))
    mixed = _vpc([ITS_SUBNETS[0], "subnet-0eeeeeeeeeeeeeeee"], ITS_GROUP)
    assert decide(action, INTERCEPTOR, **mixed) == "deny:LambdaOnlyInTheInterceptorSubnets"
    assert decide(action, INTERCEPTOR, **_vpc(["subnet-0eeeeeeeeeeeeeeee"], ITS_GROUP)) == (
        "deny:LambdaOnlyInTheInterceptorSubnets")
    assert decide(action, INTERCEPTOR, **_vpc(ITS_SUBNETS, ["sg-0ffffffffffffffff"])) == (
        "deny:LambdaOnlyBehindTheInterceptorSecurityGroup")
    assert decide(action, INTERCEPTOR, **_vpc(ITS_SUBNETS, [*ITS_GROUP, "sg-0ffffffffffffffff"])) \
        == "deny:LambdaOnlyBehindTheInterceptorSecurityGroup"
    # every host stack has the two denials: no parameter or condition takes them away
    document = _load()["Resources"]["HostRoleRunsCode"]["Properties"]["PolicyDocument"]
    by_sid = {s["Sid"]: s for s in document["Statement"] if "Sid" in s}
    assert {"LambdaOnlyInTheInterceptorSubnets",
            "LambdaOnlyBehindTheInterceptorSecurityGroup"} <= set(by_sid)


def test_a_code_evaluator_is_never_in_a_vpc():
    assert allowed("lambda:CreateFunction", EVALUATOR)
    verdict = decide("lambda:CreateFunction", EVALUATOR, **_vpc(ITS_SUBNETS, ITS_GROUP))
    assert verdict == "deny:LambdaEvaluatorsNotInAVpc", verdict
    # the back end sends no VpcConfig for an evaluator (evaluation/plan/assets.py)
    source = (EC2.parents[1] / "backend" / "app" / "evaluation" / "plan" / "assets.py").read_text(
        encoding="utf-8")
    assert "VpcConfig" not in source


# ---------------------------------------------------------------------------
# parameters
# ---------------------------------------------------------------------------


def _parameter(name: str, region: str = REGION) -> str:
    return f"arn:{PARTITION}:ssm:{region}:{ACCOUNT}:parameter{name}"


def test_the_host_reads_the_parameters_it_is_given_by_name_and_no_other():
    """The SSM agent's managed policy grants `ssm:GetParameter(s)` on `*`, and a
    SecureString under the default key needs no KMS grant: another environment's built-in
    administrator password is such a parameter, and reading it is being that
    environment's administrator. One denial takes back every parameter
    the role's own statements do not name."""
    own = [
        _parameter("/launchpad-console-password"),
        _parameter(f"/launchpad-litellm-{ENV}-api-key"),
        _parameter(f"/launchpad-user-7-mine-{ENV}-api-key", OTHER_REGION),  # a workspace's region
        _parameter("/cdk-bootstrap/hnb659fds/version"),
        _parameter(VALUES["EntryCaCertificateParameter"]),
        _parameter(f"/launchpad/{ENV}/data-pages"),
    ]
    for action in ("ssm:GetParameter", "ssm:GetParameters"):
        for arn in own:
            assert allowed(action, arn), (action, arn)
    foreign = [
        _parameter("/launchpad-console-password-t2"),
        _parameter("/launchpad-litellm-t2-api-key"),
        _parameter("/launchpad-other-key"),               # no environment's suffix marks it
        _parameter("/launchpad/t2/data-pages"),
        _parameter("/xp/t2/entry/ca-certificate"),
        _parameter("/otherproduct/x1/database-password"),
        _parameter("/launchpad-console-password", OTHER_REGION),
    ]
    for action in ("ssm:GetParameter", "ssm:GetParameters", "ssm:GetParametersByPath",
                   "ssm:GetParameterHistory"):
        for arn in foreign:
            assert decide(action, arn) == "deny:SsmReadsNoOtherParameter", (action, arn)
    # without unified sign-in the entry's CA parameter is not this host's to read either
    plain = host_statements(UseUnifiedSignIn=False)
    assert decide("ssm:GetParameter", _parameter(VALUES["EntryCaCertificateParameter"]),
                  plain) == "deny:SsmReadsNoOtherParameter"
    # writes keep their own statement, and the denial is about reads only
    assert allowed("ssm:PutParameter", _parameter(f"/launchpad-litellm-{ENV}-api-key"))
    [denial] = [s for s in host_statements() if s["Sid"] == "SsmReadsNoOtherParameter"]
    assert denial["Action"] == "ssm:GetParameter*" and "Resource" not in denial


@pytest.mark.parametrize("action", [
    "ssm:PutParameter", "ssm:DeleteParameter", "ssm:DeleteParameters", "ssm:AddTagsToResource",
    "ssm:RemoveTagsFromResource", "ssm:LabelParameterVersion", "ssm:UnlabelParameterVersion",
])
def test_the_host_reads_the_chat_channels_secret_and_does_nothing_else_to_it(action):
    """The application secret of the chat channel is its owner's to write. Asked of EVERY
    statement of the role, with every condition on — not of the one statement that writes
    the model keys: a write granted anywhere else would pass a test that looks there only."""
    secret = _parameter(f"/launchpad-feishu-{ENV}-app-secret")
    conditions = {**CONDITIONS, "UseDataPages": True, "HasModelKeyParameter": True}
    statements = host_statements(**conditions)
    for resource in _load()["Resources"].values():   # the optional policies' SSM statements
        if resource["Type"] == "AWS::IAM::Policy":
            ssm = [s for s in resource["Properties"]["PolicyDocument"]["Statement"]
                   if "ssm:" in json.dumps(s["Action"])]
            statements += _render(ssm, conditions)
    assert decide("ssm:GetParameter", secret, statements).startswith("allow:")
    assert not decide(action, secret, statements).startswith("allow:"), action
    # and no statement that allows anything on it allows more than the read
    for statement in statements:
        if statement["Effect"] != "Allow" or statement.get("Sid") == SSM_CORE["Sid"]:
            continue
        if any(_glob(pattern, secret) for pattern in _as_list(statement.get("Resource", []))
               if pattern != "*"):
            actions = _as_list(statement["Action"])
            assert all(a.lower().startswith("ssm:getparameter") for a in actions), statement


def test_the_host_reads_the_operators_model_key_parameter_only_when_the_stack_names_it():
    """The model gateway's key may stay in a parameter the operator already has. The stack
    is told its name and the role gains the read of that ONE parameter in its own region —
    not a family, and nothing but the read: the console does not write, tag or delete what
    is not its environment's."""
    given = _parameter("/" + VALUES["ModelKeyParameter"])
    # a stack that names none: the role has no such read
    assert VALUES["ModelKeyParameter"] not in json.dumps(host_statements())
    assert decide("ssm:GetParameter", given) == "deny:SsmReadsNoOtherParameter"
    named = host_statements(HasModelKeyParameter=True)
    for action in ("ssm:GetParameter", "ssm:GetParameters"):
        assert decide(action, given, named).startswith("allow:"), action
    assert decide("ssm:GetParameter", given, named) == "allow:ReadLaunchpadSecretParameters"
    for action in ("ssm:PutParameter", "ssm:DeleteParameter", "ssm:AddTagsToResource",
                   "ssm:LabelParameterVersion"):
        assert not decide(action, given, named).startswith("allow:"), action
    # that name only: not its neighbours, not the same name in another region
    for other in (_parameter("/launchpad-litellm-t2-api-keys"),
                  _parameter("/launchpad-modelgw-t2-api-key"),
                  _parameter("/launchpad-console-password-t2"),
                  _parameter("/" + VALUES["ModelKeyParameter"], OTHER_REGION)):
        assert decide("ssm:GetParameter", other, named) == "deny:SsmReadsNoOtherParameter", other
    # and the statements differ from the unnamed stack's by those two resources alone
    def without(statements):
        return json.dumps(statements).replace(json.dumps(given) + ", ", "").replace(
            ", " + json.dumps(given), "")
    assert without(named) == json.dumps(host_statements())
    assert json.dumps(named).count(json.dumps(given)) == 2


def test_the_parameter_allowlist_is_exactly_what_the_roles_statements_name():
    """The denial lists what is exempt; the grants are elsewhere — three statements of the
    inline policy and two optional policies. A parameter granted and not exempt is denied
    (an explicit deny wins): the host would stop reading it without any test of the grant
    noticing. The two lists are compared here, with every condition on."""
    resources = _load()["Resources"]
    conditions = {**CONDITIONS, "UseDataPages": True, "HasModelKeyParameter": True}
    statements = host_statements(**conditions)
    for resource in resources.values():
        if resource["Type"] == "AWS::IAM::Policy":
            reads = [s for s in resource["Properties"]["PolicyDocument"]["Statement"]
                     if "ssm:" in json.dumps(s["Action"])]
            statements += _render(reads, conditions)

    def name(arn: str) -> str:
        return arn.split(":parameter", 1)[1]

    granted = {
        name(r) for s in statements if s["Effect"] == "Allow" and s["Sid"] != SSM_CORE["Sid"]
        and any(a.lower().startswith("ssm:getparameter") for a in _as_list(s["Action"]))
        for r in _as_list(s["Resource"])
    }
    [denial] = [s for s in statements if s["Sid"] == "SsmReadsNoOtherParameter"]
    exempt = {name(r) for r in denial["NotResource"]}
    assert granted == exempt == {
        "/launchpad-console-password", f"/launchpad-*-{ENV}-api-key",
        "/launchpad-litellm-t2-api-key",  # the operator's, named by the stack
        "/cdk-bootstrap/*", f"/xp/{ENV}/entry/ca-certificate", f"/launchpad/{ENV}/data-pages",
        # the chat channel's application secret: read by root's unit, never by the
        # channel process (test_feishu_channel_unit.py)
        f"/launchpad-feishu-{ENV}-app-secret",
    }
    # every place the host scripts read a parameter is one of those
    readers = {
        "bootstrap-host.sh": "LAUNCHPAD_BOOT_CONSOLE_PASSWORD_PARAMETER",
        "cdk-cli.sh": "/cdk-bootstrap/${LAUNCHPAD_CDK_BOOTSTRAP_QUALIFIER}/version",
        "entry-ca-cert.sh": "PARAMETER", "unified-signin-env.sh": "CA_PARAMETER",
        "data-pages.sh": "/launchpad/",
    }
    fetch = (EC2.parents[1] / "channels" / "feishu" / "packaging" / "fetch-app-secret")
    assert "launchpad-feishu-*-app-secret) ;;" in fetch.read_text(encoding="utf-8")
    for script, marker in readers.items():
        text = (EC2 / script).read_text(encoding="utf-8")
        assert "ssm get-parameter" in text and marker in text, script
    others = sorted(path.name for path in EC2.glob("*.sh")
                    if "ssm get-parameter" in path.read_text(encoding="utf-8")
                    and path.name not in readers)
    assert others == [], others


# ---------------------------------------------------------------------------
# the optional policies, and the size of it all
# ---------------------------------------------------------------------------


def test_the_optional_policies_hold_named_reads_only():
    """`host_statements()` leaves the five `AWS::IAM::Policy` resources out. That is sound
    only while they hold what is pinned here: a read of one named secret, one named
    parameter, an invoke of one named function — nothing about IAM, stacks, buckets or
    roles, nothing on `*`."""
    policies = {name: r["Properties"] for name, r in _load()["Resources"].items()
                if r["Type"] == "AWS::IAM::Policy"}
    assert sorted(policies) == ["ConsoleTlsCertificateRead", "DataPagesSettingsRead",
                                "IdentityApplicationsInvoke", "IdentityDirectoryInvoke",
                                "UnifiedSignInRead"]
    for name, properties in policies.items():
        assert properties["Roles"] == [{"Ref": "InstanceRole"}], name
        for statement in properties["PolicyDocument"]["Statement"]:
            assert statement["Effect"] == "Allow", name
            assert set(_as_list(statement["Action"])) <= {
                "secretsmanager:GetSecretValue", "ssm:GetParameter", "lambda:InvokeFunction"}, name
            assert "NotAction" not in statement and "NotResource" not in statement, name
            for resource in _as_list(statement["Resource"]):
                text = json.dumps(resource)
                assert resource != "*" and "*" not in text.replace("??????", ""), (name, text)


#: COA's function behind "open a data domain to agents" and the table whose control item it
#: writes (coa/infra mcp-stack). The console's pages reach it through COA's API, as the
#: signed-in person; the host itself has no way to it.
AGENT_ACCESS_FUNCTION = f"coa3-{ENV}-agent-access-api"


@pytest.mark.parametrize("action", [
    "lambda:InvokeFunction", "lambda:InvokeFunctionUrl", "lambda:UpdateFunctionCode",
    "lambda:UpdateFunctionConfiguration", "lambda:AddPermission",
])
def test_the_host_cannot_call_or_change_the_function_that_opens_a_data_domain_to_agents(action):
    """Which data domains agents may query is changed by a person, through COA's API, where
    COA's authorizer decides it. A host that could invoke that function would decide it
    with a request of its own making."""
    function = f"arn:{PARTITION}:lambda:{REGION}:{ACCOUNT}:function:{AGENT_ACCESS_FUNCTION}"
    assert not allowed(action, function)
    assert not allowed(action, function + ":1")


@pytest.mark.parametrize("action", [
    "dynamodb:UpdateItem", "dynamodb:PutItem", "dynamodb:DeleteItem", "dynamodb:BatchWriteItem",
])
def test_the_host_cannot_write_the_item_that_says_which_data_domains_are_open(action):
    table = f"arn:{PARTITION}:dynamodb:{REGION}:{ACCOUNT}:table/coa3-{ENV}-mcp-service-calls"
    assert not allowed(action, table)


# ── the data service's key (contract amendment 20) ────────────────────────────

USER_TOKEN_KEY = f"arn:{PARTITION}:kms:{REGION}:{ACCOUNT}:key/11111111-2222-4333-8444-555555555555"
USER_TOKEN_ALIAS = f"alias/launchpad-coa-user-token-{ENV}"
USER_TOKEN_USE = "coa-user-token/1"


def test_the_host_encrypts_a_persons_token_for_the_data_service_and_does_nothing_else_with_a_key():
    """The half of the grant that is the host's: ``kms:Encrypt`` under the key that carries
    this environment's alias, for the one use. The other half is the key's own policy
    (COA's MCP stack), which gives decryption to the data service's runtime alone."""
    assert decide("kms:Encrypt", USER_TOKEN_KEY, kms_use=USER_TOKEN_USE,
                  kms_aliases=[USER_TOKEN_ALIAS]) == "allow:EncryptUserTokensForTheDataService"
    # a key with several aliases, one of them this one
    assert allowed("kms:Encrypt", USER_TOKEN_KEY, kms_use=USER_TOKEN_USE,
                   kms_aliases=["alias/another", USER_TOKEN_ALIAS])
    # the back end names the key by ARN; the alias is the key's, not the request's
    statement = next(s for s in host_statements()
                     if s.get("Sid") == "EncryptUserTokensForTheDataService")
    assert statement["Action"] == "kms:Encrypt" and set(statement["Condition"]) == {
        "StringEquals", "ForAnyValue:StringEquals"}
    assert "kms:RequestAlias" not in json.dumps(statement)


@pytest.mark.parametrize("context", [
    {},                                                                 # no context at all
    {"kms_use": USER_TOKEN_USE},                                        # a key without the alias
    {"kms_aliases": [USER_TOKEN_ALIAS]},                                # no use stated
    {"kms_use": "coa-user-token/2", "kms_aliases": [USER_TOKEN_ALIAS]},  # another use
    {"kms_use": USER_TOKEN_USE, "kms_aliases": ["alias/launchpad-coa-user-token-t2"]},
    {"kms_use": USER_TOKEN_USE, "kms_aliases": ["alias/aws/ssm"]},
    {"kms_use": USER_TOKEN_USE, "kms_aliases": [f"alias/launchpad-principal-{ENV}"]},
], ids=["bare", "no-alias", "no-use", "another-use", "another-environment", "aws-key",
        "signing-key"])
def test_the_host_encrypts_under_no_other_key_and_for_no_other_use(context):
    assert not allowed("kms:Encrypt", USER_TOKEN_KEY, **context)


@pytest.mark.parametrize("action", [
    "kms:Decrypt", "kms:ReEncryptFrom", "kms:ReEncryptTo", "kms:GenerateDataKey",
    "kms:GenerateDataKeyWithoutPlaintext", "kms:CreateGrant", "kms:PutKeyPolicy",
    "kms:CreateAlias", "kms:UpdateAlias", "kms:DeleteAlias", "kms:DisableKey",
    "kms:ScheduleKeyDeletion", "kms:DescribeKey",
])
def test_the_host_cannot_read_what_it_encrypted_nor_move_the_key_or_its_alias(action):
    """It holds every person's refresh token already; what this keeps is the picture — the
    host encrypts, the data service decrypts — and the alias out of the host's hands (an
    alias can be pointed at another key)."""
    for resource in (USER_TOKEN_KEY, f"arn:{PARTITION}:kms:{REGION}:{ACCOUNT}:{USER_TOKEN_ALIAS}"):
        assert not allowed(action, resource, kms_use=USER_TOKEN_USE,
                           kms_aliases=[USER_TOKEN_ALIAS])


def test_that_statement_is_the_roles_only_one_about_a_key():
    kms = [s.get("Sid") for s in host_statements()
           if any(str(a).lower().startswith("kms:") for a in _as_list(s["Action"]))]
    assert kms == ["EncryptUserTokensForTheDataService"]


def test_the_optional_invoke_policies_cannot_name_that_function():
    """The two optional policies name the identity stack's functions: one by a parameter
    whose pattern ends in `-idp-directory`, one derived from it. Neither can be made to
    name the agent-access function by a deployment input."""
    template = _load()
    pattern = template["Parameters"]["IdentityDirectoryFunctionName"]["AllowedPattern"]
    assert re.fullmatch(pattern, "coa3-t1-idp-directory")
    assert not re.fullmatch(pattern, AGENT_ACCESS_FUNCTION)
    for name in ("IdentityDirectoryInvoke", "IdentityApplicationsInvoke"):
        document = template["Resources"][name]["Properties"]["PolicyDocument"]
        for statement in document["Statement"]:
            text = json.dumps(statement["Resource"])
            assert "agent-access" not in text and "*" not in text, name
            assert "IdentityDirectoryFunctionName" in text or "-idp-applications" in text, name


#: IAM and AWS STS quotas: the inline policies of one role hold 10,240 characters IN ALL, a
#: customer managed policy 6,144; white space is not counted; neither can be raised.
INLINE_LIMIT, MANAGED_LIMIT = 10240, 6144
#: how much of each is kept free. Not measured against IAM (no account was touched): the
#: count below is ours, of the rendered JSON without white space, and IAM's may differ by
#: how it writes a document — which is what the quarter is for, beside room to grow.
FREE = 0.25
#: the LONGEST value each name can take: the parameters' own MaxLength / AllowedPattern, the
#: longest region name of the partition, a stack name of CloudFormation's full 128
LONGEST = {
    "AWS::Partition": "aws-cn", "AWS::AccountId": ACCOUNT, "AWS::Region": "cn-northwest-1",
    "AWS::StackName": "s" * 128, "EnvName": "abc",
    "DataVolumeId": "vol-0123456789abcdef0",
    "PrivateSubnetIds": "subnet-0123456789abcdef0,subnet-0123456789abcdef1",
    "PolicyInterceptorSecurityGroup": "sg-0123456789abcdef0",
}
#: parameters whose length the template itself bounds (MaxLength)
BOUNDED = ("ConsolePasswordParameter", "ModelKeyParameter", "CodeBucket", "ConsoleTlsSecretName",
           "UnifiedSignInSecretName", "EntryCaCertificateParameter",
           "IdentityDirectoryFunctionName")


def _document_sizes() -> tuple[dict[str, int], dict[str, int]]:
    """(inline policies, managed policies) → characters without white space, every
    optional part ON and every name as long as it can be."""
    template = _load()
    longest = dict(LONGEST)
    for name in BOUNDED:
        longest[name] = "p" * int(template["Parameters"][name]["MaxLength"])
    longest["Stem"] = longest["IdentityDirectoryFunctionName"]  # the applications function

    def render(node):
        if isinstance(node, list):
            return [item for item in (render(i) for i in node) if item is not None]
        if not isinstance(node, dict):
            return node
        if set(node) == {"Fn::Sub"}:
            text = node["Fn::Sub"][0] if isinstance(node["Fn::Sub"], list) else node["Fn::Sub"]
            return re.sub(r"\$\{([^}]+)\}", lambda m: longest[m.group(1)], text)
        if set(node) == {"Ref"}:
            return None if node["Ref"] == "AWS::NoValue" else longest[node["Ref"]]
        if set(node) == {"Fn::If"}:
            return render(node["Fn::If"][1])   # every condition ON: the longer branch
        if set(node) == {"Fn::Split"}:
            return render(node["Fn::Split"][1]).split(node["Fn::Split"][0])
        return {key: render(value) for key, value in node.items()}

    def size(document) -> int:
        return len(re.sub(r"\s", "", json.dumps(render(document))))

    resources = template["Resources"]
    inline = {p["PolicyName"]: size(p["PolicyDocument"])
              for p in resources["InstanceRole"]["Properties"]["Policies"]}
    managed = {}
    for name, resource in resources.items():
        if resource["Type"] == "AWS::IAM::Policy":
            inline[resource["Properties"]["PolicyName"]] = size(
                resource["Properties"]["PolicyDocument"])
        elif resource["Type"] == "AWS::IAM::ManagedPolicy":
            managed[name] = size(resource["Properties"]["PolicyDocument"])
    return inline, managed


def test_the_roles_policies_fit_iams_limits_with_a_quarter_to_spare():
    """The role's statements do not fit one role's inline policies together
    with the five optional policies (about 10,400 of 10,240 characters: the host stack of
    an environment with every option on would not create), so the two parts about what the
    host makes are managed policies. All three documents are counted here the way
    IAM's quota page says it counts — without white space — with every optional policy on
    and every name at its longest, and a quarter of each limit is kept free."""
    inline, managed = _document_sizes()
    assert len(inline) == 6 and tuple(managed) == ROLE_MANAGED_POLICIES, (inline, managed)
    assert sum(inline.values()) <= INLINE_LIMIT * (1 - FREE), (sum(inline.values()), inline)
    for name, count in managed.items():
        assert count <= MANAGED_LIMIT * (1 - FREE), (name, count)
    # one role takes ten managed policies by default: the agent's and these two
    assert len(_load()["Resources"]["InstanceRole"]["Properties"]["ManagedPolicyArns"]) == 3


def test_every_name_in_those_policies_has_a_bound():
    """The count above is only as good as the longest name: each parameter that reaches a
    policy either has a MaxLength in the template or a shape that fixes its length."""
    template = _load()
    text = json.dumps([template["Resources"][name]["Properties"]
                       for name in ("InstanceRole", *ROLE_MANAGED_POLICIES)]
                      + [r["Properties"] for r in template["Resources"].values()
                         if r["Type"] == "AWS::IAM::Policy"])
    used = set(re.findall(r"\$\{([A-Za-z:]+)\}", text)) | set(re.findall(r'"Ref": "(\w+)"', text))
    used -= {"AWS::NoValue", "InstanceRole", "EnvSuffix", *ROLE_MANAGED_POLICIES}
    assert used == set(LONGEST) | set(BOUNDED) | {"Stem"}, sorted(used ^ (
        set(LONGEST) | set(BOUNDED) | {"Stem"}))
    for name in BOUNDED:
        assert int(template["Parameters"][name]["MaxLength"]) <= 128, name


# ---------------------------------------------------------------------------
# the boundary itself (the host state stack)
# ---------------------------------------------------------------------------


def _boundary() -> dict:
    state = yaml.load((EC2 / "launchpad-host-state.yaml").read_text(encoding="utf-8"),
                      Loader=_CfnLoader)
    return state["Resources"]["RoleBoundary"]


def boundary_statements() -> list[dict]:
    return _render(_boundary()["Properties"]["PolicyDocument"]["Statement"], {})


def test_the_boundary_is_the_state_stacks_and_is_named_as_the_host_template_expects():
    """In the stack that outlives a host: a policy that is some role's boundary cannot be
    deleted, so a host stack that owned it could not be deleted — or created again under
    the same name — while an Agent's role exists (`host_rebuild`)."""
    resource = _boundary()
    assert resource["Type"] == "AWS::IAM::ManagedPolicy"
    assert resource["DeletionPolicy"] == "RetainExceptOnCreate"
    assert resource["UpdateReplacePolicy"] == "Retain"
    name = resource["Properties"]["ManagedPolicyName"]
    assert name == {"Fn::Sub": "launchpad-role-boundary-${EnvName}"}
    assert BOUNDARY.endswith(":policy/" + _sub(name["Fn::Sub"]))
    state = yaml.load((EC2 / "launchpad-host-state.yaml").read_text(encoding="utf-8"),
                      Loader=_CfnLoader)
    assert state["Outputs"]["RoleBoundaryArn"]["Value"] == {"Ref": "RoleBoundary"}
    # not the host stack's: its managed policies are the two parts of the host's own role
    host_managed = {name for name, r in _load()["Resources"].items()
                    if r["Type"] == "AWS::IAM::ManagedPolicy"}
    assert host_managed == set(ROLE_MANAGED_POLICIES)
    assert "launchpad-role-boundary" not in json.dumps(
        [_load()["Resources"][name]["Properties"].get("ManagedPolicyName", "")
         for name in host_managed])


def test_the_boundary_holds_no_action_that_makes_or_changes_an_identity_a_stack_or_code():
    statements = boundary_statements()
    assert all(s["Effect"] == "Allow" for s in statements)
    assert all("NotAction" not in s and "NotResource" not in s and "Condition" not in s
               for s in statements)
    actions = sorted({a for s in statements for a in _as_list(s["Action"])})
    services = {a.split(":", 1)[0] for a in actions}
    assert services == {"bedrock-agentcore", "secretsmanager", "s3", "ecr", "logs", "xray",
                        "cloudwatch", "es", "sqs", "lambda", "elasticfilesystem", "s3files",
                        "ec2"}
    for action in actions:
        name = action.split(":", 1)[1]
        assert name != "*" and not name.startswith("*"), action
    # what a role under the boundary could use to become something else, or to run code
    # of its own choosing under another role
    for forbidden in (
        "iam:PassRole", "iam:CreateRole", "iam:PutRolePolicy", "iam:AttachRolePolicy",
        "iam:CreateAccessKey", "iam:UpdateAssumeRolePolicy", "sts:AssumeRole",
        "cloudformation:CreateStack", "cloudformation:UpdateStack",
        "lambda:CreateFunction", "lambda:UpdateFunctionCode",
        "lambda:UpdateFunctionConfiguration", "lambda:AddPermission",
        "codebuild:CreateProject", "codebuild:StartBuild", "codebuild:UpdateProject",
        "bedrock-agentcore:CreateAgentRuntime", "bedrock-agentcore:UpdateAgentRuntime",
        "bedrock-agentcore:CreateGateway", "bedrock-agentcore:UpdateGateway",
        "bedrock-agentcore:CreateGatewayTarget",
        "bedrock-agentcore:CreateApiKeyCredentialProvider",
        "bedrock-agentcore:CreateCodeInterpreter",
        "ssm:GetParameter", "ssm:PutParameter", "ssm:SendCommand", "kms:Decrypt", "kms:Sign",
        "secretsmanager:PutSecretValue", "secretsmanager:CreateSecret",
        "s3:PutBucketPolicy", "s3:CreateBucket", "s3:DeleteBucket",
        "ec2:RunInstances", "ec2:CreateTags", "ec2:ModifyInstanceAttribute",
        "logs:DeleteLogGroup", "logs:PutResourcePolicy", "logs:PutSubscriptionFilter",
        "ecr:SetRepositoryPolicy", "ecr:CreateRepository", "ecr:DeleteRepository",
    ):
        for resource in ("*", OWN_ROLE, BOUNDARY, f"arn:{PARTITION}:s3:::any-bucket"):
            assert decide(forbidden, resource, statements) == "", forbidden
    # a managed policy holds at most 6144 characters, white space not counted
    document = {"Version": "2012-10-17", "Statement": statements}
    assert len(re.sub(r"\s", "", json.dumps(document))) < 6144


def test_under_the_boundary_a_role_reaches_this_environments_data_only():
    statements = boundary_statements()

    def may(action: str, resource: str) -> bool:
        return decide(action, resource, statements).startswith("allow:")

    artifacts = f"arn:{PARTITION}:s3:::launchpad-artifacts-{ACCOUNT}-{REGION}-{ENV}"
    assert may("s3:GetObject", artifacts + "/skills/a/SKILL.md")
    assert may("s3:ListBucket", artifacts)
    for bucket in (f"launchpad-artifacts-{ACCOUNT}-{REGION}-t2",
                   f"launchpad-artifacts-{ACCOUNT}-{REGION}", LEDGER_BACKUP_BUCKET,
                   f"cdk-hnb659fds-assets-{ACCOUNT}-{REGION}", f"otherproduct-x1-data-{ACCOUNT}"):
        arn = f"arn:{PARTITION}:s3:::{bucket}"
        assert not may("s3:GetObject", arn + "/k") and not may("s3:PutObject", arn + "/k")
        assert not may("s3:ListBucket", arn)
    assert not may("s3:PutBucketPolicy", artifacts) and not may("s3:DeleteBucket", artifacts)
    domain = f"arn:{PARTITION}:es:{REGION}:{ACCOUNT}:domain"
    assert may("es:ESHttpPost", f"{domain}/lp-memory-{REGION}-{ENV}/launchpad-{ENV}-memory/_search")
    assert not may("es:ESHttpPost", f"{domain}/lp-memory-{REGION}-t2/x/_search")
    assert not may("es:ESHttpDelete", f"{domain}/lp-memory-{REGION}-{ENV}/x")
    function = f"arn:{PARTITION}:lambda:{REGION}:{ACCOUNT}:function"
    assert may("lambda:InvokeFunction", f"{function}:launchpad-evalfn-0123456789ab")
    assert may("lambda:InvokeFunction", f"{function}:launchpad-evalfn-0123456789ab:3")
    assert may("lambda:InvokeFunction", f"{function}:launchpad-policy-interceptor-{ENV}")
    assert may("lambda:InvokeFunction", f"{function}:launchpad-hr-database-{ENV}:7")
    # this environment's, by the END of the name: not another environment's function, and
    # not one whose name merely begins the same way (the identity provider's functions are
    # "<prefix>-<env>-idp-…", and the administration one must stay out of reach whatever
    # the prefix is)
    for name in ("launchpad-policy-interceptor-t2", f"launchpad-x-{ENV}-idp-init",
                 f"launchpad-{ENV}-idp-init", "launchpad-hr-database",
                 f"launchpad-x-{ENV}-idp-init:1"):
        assert not may("lambda:InvokeFunction", f"{function}:{name}"), name
    assert not may("lambda:InvokeFunction", f"{function}:otherproduct-x1-idp-init")
    secret = f"arn:{PARTITION}:secretsmanager:{REGION}:{ACCOUNT}:secret"
    assert may("secretsmanager:GetSecretValue",
               f"{secret}:bedrock-agentcore-identity!default/apikey/launchpad-x-{ENV}-AbCdEf")
    assert not may("secretsmanager:GetSecretValue", f"{secret}:otherproduct/x1/login-client-AbCdEf")
    repository = f"arn:{PARTITION}:ecr:{REGION}:{ACCOUNT}:repository"
    assert may("ecr:PutImage", f"{repository}/launchpad-agents-{ENV}")
    assert not may("ecr:PutImage",
                   f"{repository}/cdk-hnb659fds-container-assets-{ACCOUNT}-{REGION}")


# ---------------------------------------------------------------------------
# the roles the CDK stack makes and the host then writes
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def base_template() -> dict:
    """The base stack WITH the memory stack built next to it: the memory stack's grants
    to the shared execution role land in that role's policy, which is the base stack's."""
    app = cdk.App(context={"env_name": ENV})
    env = cdk.Environment(account=ACCOUNT, region=REGION)
    base = LaunchpadBaseStack(app, f"launchpad-base-{ENV}", env=env)
    domain = LaunchpadMemoryDomainStack(app, f"{DOMAIN_STACK_NAME}-{ENV}", env=env)
    memory = LaunchpadMemoryStack(app, f"launchpad-memory-{ENV}", base=base, env=env)
    memory.add_dependency(domain)
    return dict(Template.from_stack(base).to_json())


def _bounded_roles(template: dict) -> dict[str, dict]:
    return {logical: r for logical, r in template["Resources"].items()
            if r["Type"] == "AWS::IAM::Role" and "PermissionsBoundary" in r["Properties"]}


def test_the_two_roles_the_host_writes_after_the_cdk_made_them_carry_the_boundary(base_template):
    """The interceptor's invoke grant is a `PutRolePolicy` on the hub's gateway role, and
    both roles are handed to AgentCore by the host: the statement that allows either
    asks for the boundary, so the CDK stack makes them with it — by name, the policy is
    the host state stack's."""
    roles = _bounded_roles(base_template)
    names = sorted(r["Properties"]["RoleName"] for r in roles.values())
    assert names == [f"launchpad-agent-execution-role-{REGION}-{ENV}",
                     f"launchpad-gateway-role-{REGION}-{ENV}"]
    for role in roles.values():
        boundary = role["Properties"]["PermissionsBoundary"]
        assert _resolve(boundary, base_template) == BOUNDARY, boundary
        assert {"Ref": "AWS::Partition"} in boundary["Fn::Join"][1]  # no partition literal
        name = f"{IAM}:role/{role['Properties']['RoleName']}"
        assert allowed("iam:PutRolePolicy", name, iam_PermissionsBoundary=BOUNDARY)
        assert allowed("iam:PassRole", name,
                       iam_PassedToService="bedrock-agentcore.amazonaws.com")  # cn-lint: allow


def _resolve(node, template: dict) -> str | None:
    """A CDK-rendered ARN as text, or None when it names something this test cannot place
    (an import from another stack). Physical names come from the resources' own
    properties, which these stacks always set."""
    if isinstance(node, str):
        return node
    if set(node) == {"Ref"}:
        pseudo = {"AWS::Partition": PARTITION, "AWS::AccountId": ACCOUNT, "AWS::Region": REGION}
        if node["Ref"] in pseudo:
            return pseudo[node["Ref"]]
        resource = template["Resources"].get(node["Ref"], {})
        for key in ("BucketName", "RepositoryName", "FunctionName", "QueueName", "RoleName"):
            if key in resource.get("Properties", {}):
                return str(resource["Properties"][key])
        return None
    if set(node) == {"Fn::GetAtt"}:
        logical, attribute = node["Fn::GetAtt"]
        resource = template["Resources"].get(logical, {})
        props = resource.get("Properties", {})
        if attribute != "Arn":
            return None
        if resource.get("Type") == "AWS::S3::Bucket":
            return f"arn:{PARTITION}:s3:::{props['BucketName']}"
        if resource.get("Type") == "AWS::Lambda::Function":
            return f"arn:{PARTITION}:lambda:{REGION}:{ACCOUNT}:function:{props['FunctionName']}"
        if resource.get("Type") == "AWS::ECR::Repository":
            return f"arn:{PARTITION}:ecr:{REGION}:{ACCOUNT}:repository/{props['RepositoryName']}"
        if resource.get("Type") == "AWS::SQS::Queue":
            return f"arn:{PARTITION}:sqs:{REGION}:{ACCOUNT}:{props['QueueName']}"
        return None
    if set(node) == {"Fn::Join"}:
        separator, parts = node["Fn::Join"]
        resolved = [_resolve(part, template) for part in parts]
        return None if None in resolved else separator.join(resolved)
    return None


def _inside(pattern: str, boundary_pattern: str, *, fold: bool = False) -> bool:
    """Every string `pattern` matches is matched by `boundary_pattern`: a `*` of the inner
    pattern may only be absorbed by a `*` of the outer one."""
    if fold:
        pattern, boundary_pattern = pattern.lower(), boundary_pattern.lower()
    regex = "".join(".*" if c == "*" else "[^*]" if c == "?" else re.escape(c)
                    for c in boundary_pattern)
    return re.fullmatch(regex, pattern, re.S) is not None


def test_a_wildcard_is_inside_another_only_when_the_outer_one_absorbs_it():
    assert _inside("s3:GetObject", "s3:GetObject*", fold=True)
    assert _inside("s3:GetObject*", "s3:GetObject*", fold=True)
    assert not _inside("s3:GetObject*", "s3:GetObject", fold=True)
    assert not _inside("s3:*", "s3:GetObject*", fold=True)
    assert _inside("arn:x:s3:::b-1-t1/skills/*", "arn:x:s3:::b-*-t1/*")
    assert not _inside("arn:x:s3:::b-*", "arn:x:s3:::b-*-t1")
    assert _inside("anything", "*") and _inside("*", "*") and not _inside("*", "a*")


def test_what_the_cdk_writes_into_those_two_roles_is_inside_the_boundary(base_template):
    """A grant the boundary does not cover is silently without effect: the stack deploys,
    the Agent is denied. Every statement of every policy attached to the two roles — the
    base stack's grants and the memory stack's — is inside the boundary, action by action
    and resource by resource."""
    boundary = [(a, r) for s in boundary_statements()
                for a in _as_list(s["Action"]) for r in _as_list(s["Resource"])]
    role_ids = set(_bounded_roles(base_template))
    checked = unresolved = 0
    sids = set()
    for logical, resource in base_template["Resources"].items():
        if resource["Type"] != "AWS::IAM::Policy":
            continue
        roles = [r for r in resource["Properties"]["Roles"] if isinstance(r, dict)]
        if not {r.get("Ref") for r in roles} & role_ids:
            continue
        for statement in resource["Properties"]["PolicyDocument"]["Statement"]:
            if statement["Effect"] != "Allow":
                continue
            sids.add(statement.get("Sid"))
            for action in _as_list(statement["Action"]):
                for node in _as_list(statement["Resource"]):
                    arn = _resolve(node, base_template)
                    if arn is None:  # an ARN this test cannot place: its action alone
                        unresolved += 1
                        inside = any(_inside(action, a, fold=True) for a, _ in boundary)
                    else:
                        inside = any(_inside(action, a, fold=True) and _inside(arn, r)
                                     for a, r in boundary)
                    assert inside, (logical, statement.get("Sid"), action, arn)
                    checked += 1
    assert checked > 60, checked
    assert unresolved == 0, unresolved
    # the memory stack's grants were among them
    assert {"MemoryExtractionQueueSend", "MemoryDomainReadWrite"} <= sids, sids
