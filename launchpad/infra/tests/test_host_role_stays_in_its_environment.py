"""The host role stays in its environment: the cases in which a name
pattern, a condition or a size limit would let the role reach further than that.

Each test states what must hold. Every check evaluates the two templates the way
`test_host_role_escalation.py` does (its `decide` / `allowed` / `boundary_statements`).
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest
import test_host_role_escalation as esc
from test_ec2_template import _load

LAUNCHPAD = Path(__file__).resolve().parents[2]
IAM = esc.IAM
LAMBDA = f"arn:{esc.PARTITION}:lambda:{esc.REGION}:{esc.ACCOUNT}:function"
SECRET = f"arn:{esc.PARTITION}:secretsmanager:{esc.REGION}:{esc.ACCOUNT}:secret"
BOTH_TAGS = {"iam:ResourceTag/launchpad:agent-id": "x", "iam:ResourceTag/launchpad:workspace": "x"}


def _may(action: str, resource: str) -> bool:
    return esc.decide(action, resource, esc.boundary_statements()).startswith("allow:")


# ---------------------------------------------------------------------------
# An environment named with digits only
# ---------------------------------------------------------------------------

#: names WITHOUT an environment suffix — what `regional_role_name` / the bucket name produce
#: when no environment name is appended. They end in the region, and a region ends in a digit.
UNSUFFIXED_ROLES = (
    f"{IAM}:role/launchpad-gateway-role-{esc.REGION}",
    f"{IAM}:role/launchpad-agent-execution-role-{esc.REGION}",
)
UNSUFFIXED_BUCKET = f"arn:{esc.PARTITION}:s3:::launchpad-artifacts-{esc.ACCOUNT}-{esc.REGION}"


def _digit_name_is_refused(name: str) -> bool:
    """Every layer that validates an environment name refuses `name`."""
    sys.path.insert(0, str(LAUNCHPAD))
    try:
        from scripts import env_guard
    finally:
        sys.path.pop(0)
    try:
        env_guard.require_env_name(name, source="test")
        guard = False
    except ValueError:
        guard = True
    template = re.fullmatch(_load()["Parameters"]["EnvName"]["AllowedPattern"], name) is None
    return guard and template


def _reach_into_unsuffixed_names() -> list[str]:
    """What the host's role, rendered for the current `esc.VALUES`, may do to a name that
    carries no environment suffix."""
    reached = []
    for role in UNSUFFIXED_ROLES:
        if esc.allowed("iam:TagRole", role):
            reached.append(f"iam:TagRole {role}")
        if esc.allowed("iam:DeleteRole", role):
            reached.append(f"iam:DeleteRole {role}")
        if esc.allowed("iam:PassRole", role,
                       iam_PassedToService="lambda.amazonaws.com"):  # cn-lint: allow
            reached.append(f"iam:PassRole {role}")
        if esc.allowed("iam:UpdateAssumeRolePolicy", role, **BOTH_TAGS):
            reached.append(f"iam:UpdateAssumeRolePolicy {role}")
    for action in ("s3:DeleteObject", "s3:PutBucketPolicy"):
        target = UNSUFFIXED_BUCKET + ("/k" if "Object" in action else "")
        if esc.allowed(action, target):
            reached.append(f"{action} {target}")
    return reached


def test_under_a_lettered_name_the_unsuffixed_names_are_out_of_reach():
    """The baseline the next test moves: with `t1` nothing above is allowed."""
    assert _reach_into_unsuffixed_names() == []


def test_a_digit_only_environment_name_does_not_reach_names_without_a_suffix(monkeypatch):
    """`^[a-z0-9]{1,3}$` admits `1`. The role patterns end in `-<env>`; a name with no
    environment suffix ends in `-<region>`, and the region ends in `-1`. So the host of an
    environment named `1` would tag, delete, pass and re-trust the unsuffixed gateway and
    execution roles (which carry no boundary) and hold `s3:*` on the unsuffixed artifacts
    bucket. Either the name is refused everywhere, or the patterns do not match."""
    monkeypatch.setitem(esc.VALUES, "EnvName", "1")
    reached = _reach_into_unsuffixed_names()
    assert _digit_name_is_refused("1") or reached == [], reached


def test_the_boundary_of_a_digit_only_environment_stays_inside_it(monkeypatch):
    monkeypatch.setitem(esc.VALUES, "EnvName", "1")
    reached = [
        what for what, ok in (
            ("s3:GetObject on the unsuffixed artifacts bucket",
             _may("s3:GetObject", UNSUFFIXED_BUCKET + "/skills/a")),
            ("lambda:InvokeFunction on launchpad-memory-extractor-<region>",
             _may("lambda:InvokeFunction", f"{LAMBDA}:launchpad-memory-extractor-{esc.REGION}")),
        ) if ok
    ]
    assert _digit_name_is_refused("1") or reached == [], reached


# ---------------------------------------------------------------------------
# The boundary must not read every environment's Identity credentials
# ---------------------------------------------------------------------------


def test_the_boundary_reads_this_environments_identity_secrets():
    """What `backend/app/services/identity_scope.py` grants, by name: model credentials
    `launchpad-*-<env>` and Connections `lpconn-<env>-*`."""
    vault = f"{SECRET}:bedrock-agentcore-identity!default"
    assert _may("secretsmanager:GetSecretValue",
                f"{vault}/apikey/launchpad-litellm-{esc.ENV}-AbCdEf")
    assert _may("secretsmanager:GetSecretValue", f"{vault}/apikey/lpconn-{esc.ENV}-crm-AbCdEf")
    assert _may("secretsmanager:GetSecretValue", f"{vault}/oauth2/lpconn-{esc.ENV}-crm-AbCdEf")


@pytest.mark.parametrize("secret", [
    "bedrock-agentcore-identity!default/apikey/launchpad-litellm-t2-AbCdEf",
    "bedrock-agentcore-identity!default/apikey/lpconn-t2-crm-AbCdEf",
    "bedrock-agentcore-identity!default/oauth2/lpconn-t2-crm-AbCdEf",
    "bedrock-agentcore-identity!default/oauth2/otherproduct-login-client-AbCdEf",
])
def test_the_boundary_does_not_read_another_environments_identity_secrets(secret):
    """The host writes the policy of every role under the boundary, so the boundary — not
    the per-role policy `identity_scope` narrows — is what a holder of the host reads. The
    host's own role has no `secretsmanager:GetSecretValue` on the vault; a boundary that
    granted the whole vault would give it, through a role it makes, every credential of the
    account."""
    assert not _may("secretsmanager:GetSecretValue", f"{SECRET}:{secret}")


# ---------------------------------------------------------------------------
# iam:PermissionsBoundary also applies to DeleteRole and
# UpdateAssumeRolePolicy (Service Authorization Reference, IAM)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("action", ["iam:UpdateAssumeRolePolicy", "iam:DeleteRole"])
def test_a_role_without_the_boundary_is_not_re_trusted_or_deleted(action):
    """A role of one of the host's names that carries NO boundary (made by hand, or in an
    environment whose roles have no permissions boundary): rewriting its trust policy to name the
    host's role is the role's whole permissions, unbounded."""
    for what, role in esc.HOST_MADE.items():
        if "evaluator" in what or "interceptor" in what:
            continue  # no trust-refresh statement for these names
        assert not esc.allowed(action, role, **BOTH_TAGS), (action, what)
        # another boundary is not this environment's either
        assert not esc.allowed(action, role, **BOTH_TAGS, iam_PermissionsBoundary=(
            f"{IAM}:policy/launchpad-role-boundary-t2")), (action, what)


# ---------------------------------------------------------------------------
# Resources named without the environment
# ---------------------------------------------------------------------------


def test_the_host_does_not_change_another_environments_code_or_images():
    reached = [
        f"{action} {resource}" for action, resource in (
            # the interceptor decides every tool call of that environment's gateway
            ("lambda:UpdateFunctionCode", f"{LAMBDA}:launchpad-policy-interceptor-t2"),
            ("lambda:UpdateFunctionConfiguration", f"{LAMBDA}:launchpad-policy-interceptor-t2"),
            ("ecr:PutImage",
             f"arn:{esc.PARTITION}:ecr:{esc.REGION}:{esc.ACCOUNT}:repository/launchpad-agents-t2"),
            ("ecr:BatchDeleteImage",
             f"arn:{esc.PARTITION}:ecr:{esc.REGION}:{esc.ACCOUNT}:repository/launchpad-agents-t2"),
            # StartBuild with a buildspec override runs under that project's role
            ("codebuild:StartBuild", f"arn:{esc.PARTITION}:codebuild:{esc.REGION}:{esc.ACCOUNT}"
                                     ":project/launchpad-agent-builder-t2"),
            ("sqs:SendMessage", f"arn:{esc.PARTITION}:sqs:{esc.REGION}:{esc.ACCOUNT}"
                                f":launchpad-memory-extract-{esc.REGION}-t2"),
        ) if esc.allowed(action, resource)
    ]
    assert reached == [], reached


# ---------------------------------------------------------------------------
# Where a function of the host's choosing is attached to the network
# ---------------------------------------------------------------------------


def test_a_function_the_host_makes_is_not_placed_in_a_network_of_its_choosing():
    """`lambda:CreateFunction` / `UpdateFunctionConfiguration` take a VpcConfig; Lambda
    offers `lambda:VpcIds`, `lambda:SubnetIds` and `lambda:SecurityGroupIds` on both. With
    neither statement conditioned, and the boundary allowing the network-interface actions
    on `*`, the host would put its own code behind any security group of the account."""
    statements = {s["Sid"]: s for s in esc.host_statements()}
    keys = {"lambda:VpcIds", "lambda:SubnetIds", "lambda:SecurityGroupIds"}
    unconditioned = [
        sid for sid in ("LambdaForCodeEvaluators", "LambdaForPolicyInterceptor")
        if not keys & {k for block in (statements[sid].get("Condition") or {}).values()
                       for k in block}
    ]
    denied = any(
        s["Effect"] == "Deny" and keys & {k for block in (s.get("Condition") or {}).values()
                                          for k in block}
        for s in esc.host_statements()
    )
    assert denied or unconditioned == [], unconditioned


# ---------------------------------------------------------------------------
# The instance role's inline policies must fit
# ---------------------------------------------------------------------------

#: IAM: "the total aggregate policy size (the sum size of all inline policies) per entity
#: can't exceed … Role policy size can't exceed 10,240 characters … IAM doesn't count white
#: space" (IAM and AWS STS quotas; the limit cannot be raised).
ROLE_INLINE_POLICY_LIMIT = 10240
#: the SHORTEST names the template's own patterns admit — every real name is longer
SHORTEST = {
    "AWS::Partition": esc.PARTITION, "AWS::AccountId": esc.ACCOUNT, "AWS::Region": esc.REGION,
    "AWS::StackName": "s", "EnvName": "a",
    "DataVolumeId": "vol-0123456789abcdef0",
    "ConsolePasswordParameter": "p",
    "ModelKeyParameter": "p",
    "CodeBucket": "abc",
    "ConsoleTlsSecretName": "c-entry/launchpad-tls",
    "UnifiedSignInSecretName": "c-idp/login/launchpad-web",
    "EntryCaCertificateParameter": "/c/a/entry/ca-certificate",
    "IdentityDirectoryFunctionName": "c-idp-directory",
    "Stem": "c",  # IdentityApplicationsInvoke: the directory function's name without its last word
}
#: every optional part is rendered ON, as a production environment has it (the entry
#: certificate, unified sign-in, the identity directory and applications, the data pages)


def _render_shortest(node):
    if isinstance(node, list):
        return [item for item in (_render_shortest(i) for i in node) if item is not None]
    if not isinstance(node, dict):
        return node
    if set(node) == {"Fn::Sub"}:
        text = node["Fn::Sub"][0] if isinstance(node["Fn::Sub"], list) else node["Fn::Sub"]
        return re.sub(r"\$\{([^}]+)\}", lambda m: SHORTEST[m.group(1)], text)
    if set(node) == {"Ref"}:
        return None if node["Ref"] == "AWS::NoValue" else SHORTEST[node["Ref"]]
    if set(node) == {"Fn::If"}:
        return _render_shortest(node["Fn::If"][1])
    if set(node) == {"Fn::Split"}:
        return _render_shortest(node["Fn::Split"][1]).split(node["Fn::Split"][0])
    return {key: _render_shortest(value) for key, value in node.items()}


def _inline_policy_sizes() -> dict[str, int]:
    """Characters, white space not counted, of every inline policy the template puts on
    the instance role: the role's own `Policies` and each `AWS::IAM::Policy` that names it."""
    resources = _load()["Resources"]
    documents = {p["PolicyName"]: p["PolicyDocument"]
                 for p in resources["InstanceRole"]["Properties"]["Policies"]}
    for resource in resources.values():
        if resource["Type"] == "AWS::IAM::Policy":
            assert resource["Properties"]["Roles"] == [{"Ref": "InstanceRole"}]
            documents[resource["Properties"]["PolicyName"]] = resource["Properties"][
                "PolicyDocument"]
    return {name: len(re.sub(r"\s", "", json.dumps(_render_shortest(document))))
            for name, document in documents.items()}


def test_the_role_alone_fits_the_inline_policy_limit():
    """Without the optional policies the role is created — which is why a template test
    that renders `InstanceRole.Policies` alone sees nothing wrong."""
    assert _inline_policy_sizes()["launchpad-bootstrap"] < ROLE_INLINE_POLICY_LIMIT


def test_the_instance_roles_inline_policies_fit_iams_limit_with_every_optional_policy():
    """With the entry certificate, unified sign-in, the identity directory, the applications
    function and the data pages — a production environment — every optional policy is on
    the role. Over the limit `PutRolePolicy` fails with `LimitExceeded`: a host stack does
    not create, and an update of an existing one rolls back. The sum is counted with the
    shortest names the parameters admit."""
    sizes = _inline_policy_sizes()
    assert len(sizes) == 6, sizes
    assert sum(sizes.values()) <= ROLE_INLINE_POLICY_LIMIT, (sum(sizes.values()), sizes)


# ===========================================================================
# The CDK bootstrap template, and names that only contain the environment's name
# ===========================================================================

BOOTSTRAP = Path(__file__).resolve().parents[1] / "ec2" / "launchpad-cdk-bootstrap.yaml"
LAMBDA_SERVICE = "lambda.amazonaws.com"  # cn-lint: allow — service principal


def _deploy_role_stack_patterns() -> set[str]:
    """The stack-name patterns of every CloudFormation write of the dedicated bootstrap's
    deploy role, with `${EnvName}` = t1."""
    import yaml
    from test_ec2_template import _CfnLoader

    template = yaml.load(BOOTSTRAP.read_text(encoding="utf-8"), Loader=_CfnLoader)
    [policy] = template["Resources"]["DeploymentActionRole"]["Properties"]["Policies"]
    patterns = set()
    for statement in policy["PolicyDocument"]["Statement"]:
        actions = statement["Action"] if isinstance(statement["Action"], list) else [
            statement["Action"]]
        if not any(a.startswith("cloudformation:") for a in actions):
            continue
        for resource in statement["Resource"]:
            text = resource["Fn::Sub"]
            patterns.add(text.split(":stack/", 1)[1].rsplit("/", 1)[0].replace(
                "${EnvName}", esc.ENV))
    return patterns


def test_the_dedicated_bootstraps_deploy_role_reaches_the_three_cdk_stacks():
    patterns = _deploy_role_stack_patterns()
    for stack in (f"launchpad-base-{esc.ENV}", f"launchpad-memory-{esc.ENV}",
                  f"launchpad-memory-domain-{esc.ENV}"):
        assert any(esc._glob(p, stack) for p in patterns), stack


def test_the_dedicated_bootstraps_deploy_role_does_not_reach_the_hosts_own_stacks():
    """`launchpad-*-<env>` names the three stacks of the CDK app — and
    `launchpad-cn-ec2-<env>`, `launchpad-cn-host-state-<env>` (the permissions boundary is
    a resource of that one) and `launchpad-cn-console-nlb-<env>`. Those are created by an
    operator without a service role; the deploy role may pass the bootstrap's execution
    role, so on a pattern `UpdateStack --role-arn` would put them under it, with `DeleteStack` /
    `UpdateTerminationProtection` on the same pattern. The host must not be able to
    change the stacks that define its own role and its roles' boundary: the deploy role
    names the three CDK stacks, not a pattern."""
    patterns = _deploy_role_stack_patterns()
    reached = [stack for stack in (f"launchpad-cn-ec2-{esc.ENV}",
                                   f"launchpad-cn-host-state-{esc.ENV}",
                                   f"launchpad-cn-console-nlb-{esc.ENV}")
               if any(esc._glob(p, stack) for p in patterns)]
    assert reached == [], reached


def test_a_lettered_environments_patterns_do_not_match_a_longer_or_inner_name():
    """A name that ends in `-x<env>` or `-a<env>`, a name with `-<env>-` in its middle, and a
    name with no suffix are not this environment's. Every pattern of the role ends in
    `-<env>` and an environment name holds no hyphen, so the character before the suffix
    decides."""
    role = f"{IAM}:role"
    for name in (f"launchpad-agent-demo-0123abcd-x{esc.ENV}",       # environment "xt1"
                 f"launchpad-agent-dev-{esc.ENV}-0123abcd-t2",      # "-t1-" inside, env t2
                 f"launchpad-gateway-role-{esc.REGION}-a{esc.ENV}",
                 f"launchpad-gateway-role-{esc.REGION}"):           # no suffix: ends in -1
        for action, context in (("iam:TagRole", {}),
                                ("iam:PassRole", {"iam_PassedToService": LAMBDA_SERVICE}),
                                ("iam:DeleteRole", {"iam_PermissionsBoundary": esc.BOUNDARY})):
            assert not esc.allowed(action, f"{role}/{name}", **context), (action, name)
    bucket = f"arn:{esc.PARTITION}:s3:::launchpad-artifacts-{esc.ACCOUNT}-{esc.REGION}"
    assert not esc.allowed("s3:GetObject", f"{bucket}-x{esc.ENV}/k")
    assert not esc.allowed("s3:GetObject", f"{bucket}-{esc.ENV}-t2/k")
    assert not _may("s3:GetObject", f"{bucket}-x{esc.ENV}/k")


@pytest.mark.xfail(strict=True, reason="the model-credential family "
                   "is launchpad-*-<env>-* — the only pattern not anchored on the environment. "
                   "KEPT as a known limitation: `-??????` closes it only if "
                   "Identity names the secret exactly after the provider, which was never read "
                   "on a real account, and a wrong guess denies every Agent its model key; "
                   "the boundary and identity_scope.secret_arns change together")
def test_the_boundary_does_not_read_a_secret_that_only_contains_the_environments_name():
    """Every other pattern ENDS in `-<env>`. A secret's name ends in random characters, so
    this one is `launchpad-*-<env>-*`: it also matches another environment's provider whose
    own name has `-<env>-` in it (a provider called `gateway-t1-east` in environment t2).
    `backend/app/services/identity_scope.py` writes the same pattern into the roles."""
    other = (f"{SECRET}:bedrock-agentcore-identity!default/apikey/"
             f"launchpad-gateway-{esc.ENV}-east-t2-AbCdEf")
    assert not _may("secretsmanager:GetSecretValue", other)


def test_under_the_boundary_a_role_pushes_and_queues_in_this_environment_only():
    """The boundary's half. Widening `ImagePush` to `repository/launchpad-*`
    leaves every other test green: this pins it, and the
    queue next to it."""
    repository = f"arn:{esc.PARTITION}:ecr:{esc.REGION}:{esc.ACCOUNT}:repository"
    queue = f"arn:{esc.PARTITION}:sqs:{esc.REGION}:{esc.ACCOUNT}:launchpad-memory-extract"
    assert _may("ecr:PutImage", f"{repository}/launchpad-agents-{esc.ENV}")
    assert _may("sqs:SendMessage", f"{queue}-{esc.REGION}-{esc.ENV}")
    for action, resource in (
        ("ecr:PutImage", f"{repository}/launchpad-agents-t2"),
        ("ecr:PutImage", f"{repository}/launchpad-agents"),
        ("ecr:InitiateLayerUpload", f"{repository}/launchpad-agents-x{esc.ENV}"),
        ("sqs:SendMessage", f"{queue}-{esc.REGION}-t2"),
        ("sqs:SendMessage", f"{queue}-{esc.REGION}"),
    ):
        assert not _may(action, resource), (action, resource)
