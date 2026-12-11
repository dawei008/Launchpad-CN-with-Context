"""The permission contract between the hub's EC2 role and the workspace bootstrap stages
(testing.md §6.10).

Two sources that must agree, read independently and compared — nothing copied from either:

* ``app/services/workspace_permissions.STAGE_NEEDS`` — the IAM actions each
  ``workspace_bootstrap.STAGES`` entry issues, with the resource the SERVICE authorises the call
  against (the workspace's region / account as placeholders);
* ``infra/ec2/launchpad-cn-ec2.yaml`` — the instance role's identity policy, rendered for a
  (hub region, account, parameters) pair by ``iam_policy_eval`` (``!Sub`` / ``!If`` / conditions
  resolved).

For a workspace region the evaluator answers every need the way IAM would. A need the policy
cannot grant is a FINDING: the region-pinned statements deny the other region (pinned
strict under the default parameters). In the hub region the `validate-access` probes ask
by name, because a probe listed without a resource is one the resource-scoped policy
cannot grant in ANY region, and `IamAdoptAgentRoles` names the adopted gateway / CodeBuild
roles for the trust-policy refresh;
the hub-region tests below assert the empty denial set, conditional calls included.
The hermetic twin of the live `validate-access` stage; the live one is the release smoke
``backend/scripts/e2e_workspace_region_smoke.py`` (not the gate).
"""

from __future__ import annotations

import pytest

from app.services import workspace_bootstrap as wb
from app.services import workspace_permissions as wp
from tests.consistency import iam_policy_eval as ev

HUB_REGION = "cn-northwest-1"
OTHER_REGION = "cn-north-1"
ACCOUNT = "123456789012"
PARTITION = "aws-cn"

TEMPLATE = ev.load_template()

#: botocore client name → IAM action prefix, for the differential against `_PROBES`
_IAM_PREFIX = {"bedrock-agentcore-control": "bedrock-agentcore"}
#: a boto3 operation whose IAM action is spelled differently
_IAM_ACTION = {("s3", "ListBuckets"): "ListAllMyBuckets"}


#: the environment name the template is evaluated under — its `EnvName` default, or the
#: stand-in once the parameter has none. Model-provider key parameters carry it
#: (`launchpad-*-<EnvName>-api-key`), so a need is rendered for the SAME environment.
ENV_NAME = ev.template_scope(TEMPLATE, region=HUB_REGION, account=ACCOUNT,
                             partition=PARTITION).parameters["EnvName"]


def _render(need: wp.Need, region: str, *, env_name: str = ENV_NAME) -> str:
    return need.render(partition=PARTITION, region=region, account=ACCOUNT, env_name=env_name)


def _statements(*, hub_region: str = HUB_REGION) -> list[ev.Statement]:
    scope = ev.template_scope(
        TEMPLATE, region=hub_region, account=ACCOUNT, partition=PARTITION)
    return ev.instance_role_statements(TEMPLATE, scope)


#: the environment's permissions boundary (the host state stack's policy): what a
#: `CreateRole` of the back end names and what the roles it writes carry
BOUNDARY = f"arn:{PARTITION}:iam::{ACCOUNT}:policy/launchpad-role-boundary-{ENV_NAME}"
BOUNDED = {ev.PERMISSIONS_BOUNDARY: BOUNDARY}


def _context(need: wp.Need) -> dict[str, str]:
    """The request-context keys a need's call carries: the boundary (`need.boundary`) and
    the service a role is passed to (`need.passed_to`) — exactly what the code sends, so a
    need that stops declaring either is denied here as it would be by IAM."""
    context = {}
    if need.boundary:
        context[ev.PERMISSIONS_BOUNDARY] = BOUNDARY
    if need.passed_to:
        context[ev.PASSED_TO_SERVICE] = f"{need.passed_to}.amazonaws.com"  # cn-lint: allow
    return context


def _evaluate(statements: list[ev.Statement], need: wp.Need, resource: str) -> ev.Verdict:
    return ev.evaluate(statements, need.key, resource, resource_tags=dict(need.tags),
                       context=_context(need))


def _verdicts(ws_region: str, **filters: bool) -> list[tuple[wp.Need, ev.Verdict]]:
    statements = _statements()
    out = []
    for need in wp.needs(**filters):
        out.append((need, _evaluate(statements, need, _render(need, ws_region))))
    return out


def _denied(ws_region: str, **kw: bool) -> list[str]:
    return sorted(
        f"{need.stage} · {need.key} on "
        f"{_render(need, ws_region)}"
        for need, verdict in _verdicts(ws_region, **kw) if not verdict.allowed
    )


def _denied_keys(ws_region: str, **kw: bool) -> set[tuple[str, str]]:
    return {
        (need.stage, need.key)
        for need, verdict in _verdicts(ws_region, **kw) if not verdict.allowed
    }


#: the three wildcard-resource shapes — must never return to the manifest
UNFILTERED_PROBE_SHAPES = {
    ("validate-access", "ecr:DescribeRepositories", "repository/*"),
    ("validate-access", "codebuild:ListProjects", "*"),
    ("validate-access", "iam:ListRoles", "*"),
}


# ---------------------------------------------------------------------------
# the manifest itself
# ---------------------------------------------------------------------------


def test_the_manifest_names_every_stage_and_only_partition_relative_resources():
    assert list(wp.STAGE_NEEDS) == wb.STAGE_ORDER
    for need in wp.needs(include_implicit=True):
        assert need.resource == "*" or need.resource.startswith("arn:{partition}:"), need
        rendered = need.render(partition="aws-cn", region="r", account="a")
        # only the placeholders `render` fills: partition, region, account and — for the
        # resources that carry it — the environment name
        assert "{" not in rendered and "}" not in rendered, need
        assert need.service == need.service.lower() and need.action[0].isupper(), need
    # every non-ledger stage declares at least one need; finalize is ledger-only
    for stage, entries in wp.STAGE_NEEDS.items():
        assert bool(entries) == (stage != "finalize"), stage


def test_the_manifest_covers_every_probe_the_validate_access_stage_issues():
    """Differential against the stage's own `_PROBES` table: every (client, operation) the
    stage calls is a need of the `validate-access` stage, under its IAM spelling."""
    declared = {(n.service, n.action) for n in wp.STAGE_NEEDS["validate-access"]}
    for client_name, operation, _call in wb._PROBES:
        service = _IAM_PREFIX.get(client_name, client_name)
        action = _IAM_ACTION.get((client_name, operation), operation)
        assert (service, action) in declared, (client_name, operation)
    # and the identity call the stage opens with
    assert any(n.key == "sts:GetCallerIdentity" and n.implicit
               for n in wp.STAGE_NEEDS["validate-access"])


# ---------------------------------------------------------------------------
# the evaluator (hand-built statements and the template's intrinsic functions)
# ---------------------------------------------------------------------------


def test_evaluator_matches_iam_globs_and_lets_an_explicit_deny_win():
    allow = ev.Statement("A", "Allow", ("ecr:*",), ("arn:aws-cn:ecr:r:a:repository/launchpad-*",))
    star = ev.Statement("S", "Allow", ("codebuild:ListProjects",), ("*",))
    deny = ev.Statement("D", "Deny", ("ecr:DeleteRepository",), ("*",))
    statements = [allow, star, deny]
    assert ev.evaluate(statements, "ecr:DescribeRepositories",
                       "arn:aws-cn:ecr:r:a:repository/launchpad-agents").by == "A"
    # a call without a resource is authorised against the wildcard resource, which a
    # resource-scoped statement does not match (which is why the probes ask by name)
    assert not ev.evaluate(statements, "ecr:DescribeRepositories",
                           "arn:aws-cn:ecr:r:a:repository/*").allowed
    assert ev.evaluate(statements, "codebuild:ListProjects", "*").by == "S"
    assert not ev.evaluate(statements, "codebuild:BatchGetProjects", "*").allowed
    assert ev.evaluate(statements, "ECR:describerepositories",  # actions are case-insensitive
                       "arn:aws-cn:ecr:r:a:repository/launchpad-agents").allowed
    assert not ev.evaluate(statements, "ecr:DescribeRepositories",  # resources are not
                           "arn:aws-cn:ecr:r:a:repository/Launchpad-agents").allowed
    verdict = ev.evaluate(statements, "ecr:DeleteRepository",
                          "arn:aws-cn:ecr:r:a:repository/launchpad-agents")
    assert (verdict.allowed, verdict.by) == (False, "D")
    assert ev.evaluate([], "s3:GetObject", "*").text == "DENIED (no statement matches)"


def test_evaluator_renders_sub_if_and_no_value_the_way_cloudformation_does():
    template = {
        "Parameters": {"Flag": {"Default": "false"}, "Name": {"Default": "x"}},
        "Conditions": {"On": {"Fn::Equals": [{"Ref": "Flag"}, "true"]},
                       "Off": {"Fn::Not": [{"Condition": "On"}]}},
    }
    scope = ev.template_scope(template, region="cn-north-1", account="1" * 12,
                              partition="aws-cn")
    assert ev.render({"Fn::Sub": "arn:${AWS::Partition}:ssm:${AWS::Region}:${AWS::AccountId}:"
                                 "parameter/${Name}"}, scope) == (
        "arn:aws-cn:ssm:cn-north-1:111111111111:parameter/x")
    assert ev.render({"Fn::Sub": ["${A}-${!B}", {"A": {"Ref": "Name"}}]}, scope) == "x-${B}"
    assert ev.render([{"Fn::If": ["On", "yes", {"Ref": "AWS::NoValue"}]}, "kept"], scope) == [
        "kept"]
    assert ev.render({"Fn::If": ["Off", "yes", "no"]}, scope) == "yes"
    on = ev.template_scope(template, region="cn-north-1", account="1" * 12, partition="aws-cn",
                           parameters={"Flag": "true"})
    assert ev.render({"Fn::If": ["On", "yes", "no"]}, on) == "yes"
    with pytest.raises(KeyError):
        ev.template_scope(template, region="r", account="a", partition="p",
                          parameters={"NotAParameter": "1"})


def test_the_template_renders_to_the_scoped_policy_and_never_to_an_admin_grant():
    scoped = _statements()
    assert not [s for s in scoped
                if s.effect == "Allow" and "*" in s.actions and "*" in s.resources]
    sids = {s.sid for s in scoped}
    assert {"IamReadLaunchpadRoles", "IamCreateBoundedRoles", "IamWriteBoundedRolePolicies",
            "IamTagHostMadeRoles", "IamPassHostMadeRoles",
            "EcrForLaunchpadRepos", "CodeBuildForLaunchpadProjects",
            "AgentCoreControlPlane", "ReadLaunchpadSecretParameters", ev.SSM_CORE_SID} <= sids
    # the console password, the `launchpad-*-api-key` family and the chat channel's
    # application secret (read by root's unit, docs/cn/interfaces/deploy.md §16): nothing
    # conditional
    [ssm] = [s for s in scoped if s.sid == "ReadLaunchpadSecretParameters"]
    assert len(ssm.resources) == 3 and all(":parameter/" in r for r in ssm.resources)
    assert [r.rsplit("/", 1)[1] for r in ssm.resources][-1] == "launchpad-feishu-t1-app-secret"
    assert not any(r.endswith(":parameter/") for r in ssm.resources)   # no empty-name ARN


# ---------------------------------------------------------------------------
# the contract — hub region
# ---------------------------------------------------------------------------


def test_hub_region_least_privilege_grants_every_resource_scoped_need():
    """What `make bootstrap` relies on, re-derived for the staged job: in the stack's own
    region the scoped policy covers EVERY unconditional need — the `validate-access` probes
    included, since they ask by the by-name shapes."""
    assert _denied(HUB_REGION, include_conditional=False) == []


def test_the_by_name_probes_are_granted_by_the_scoped_statements_not_by_admin():
    """Each probe of the ECR / CodeBuild / IAM trio is allowed in the
    hub region by the resource-scoped statement for its service, and the unfiltered shapes the
    manifest must never list are still denied — it is the call shape, not a wider policy."""
    statements = _statements()
    probes = {(n.key, _render(n, HUB_REGION))
              for n in wp.STAGE_NEEDS["validate-access"] if "_probe" in n.source}
    by_statement = {
        key: ev.evaluate(statements, key, resource).by for key, resource in probes
    }
    assert by_statement["ecr:DescribeRepositories"] == "EcrForLaunchpadRepos"
    assert by_statement["codebuild:BatchGetProjects"] == "CodeBuildForLaunchpadProjects"
    assert by_statement["iam:GetRole"] == "IamReadLaunchpadRoles"
    assert by_statement["bedrock-agentcore:ListGateways"] == "AgentCoreControlPlane"
    assert by_statement["s3:ListAllMyBuckets"] == "BucketNames"
    for _stage, key, suffix in UNFILTERED_PROBE_SHAPES:
        resource = (suffix if suffix == "*"
                    else f"arn:{PARTITION}:ecr:{HUB_REGION}:{ACCOUNT}:{suffix}")
        assert not ev.evaluate(statements, key, resource).allowed, (key, resource)
    # and the manifest declares none of them: no wildcard ECR resource, no list action
    declared = {(n.key, n.resource.rsplit(":", 1)[-1])
                for n in wp.STAGE_NEEDS["validate-access"]}
    assert not declared & {(k, r) for _s, k, r in UNFILTERED_PROBE_SHAPES}, declared
    assert ("ecr:DescribeRepositories", "repository/launchpad-agents-{env}") in declared


def test_hub_region_every_conditional_call_is_grantable_too():
    """Conditional needs included (the trust-policy refresh of an adopted role, the first-run
    creates, the hub-colocated memory AssumeRole): nothing the staged job can issue in the
    stack's own region is denied — `IamAdoptAgentRoles` carries the two regional role
    names of the gateway / CodeBuild role refresh."""
    assert _denied(HUB_REGION) == []


WORKSPACE_TAGS = {"launchpad:workspace": "hr-spoke", "launchpad:managed": "true"}
#: what the hub's CDK stack puts on its own roles (infra/stacks/base_stack.py) — no workspace tag
CDK_TWIN_TAGS = {"launchpad:managed": "true"}


def _role_arn(role: str) -> str:
    return f"arn:aws-cn:iam::{ACCOUNT}:role/{role}"


def test_the_trust_policy_refresh_is_granted_for_every_role_the_bootstrap_adopts():
    """`iam:UpdateAssumeRolePolicy` on each of the three roles
    `workspace_iam.ensure_role` creates and re-adopts is allowed by `IamAdoptWorkspaceRoles` —
    in both regions, for THIS environment's names (the suffix closes the pattern: names
    without a suffix, or with another one, are another environment's),
    FOR A ROLE CARRYING THE `launchpad:workspace` TAG (the manifest
    declares the tags `CreateRole` set) — while no other Allow statement carries the action
    and the roles the bootstrap never adopts stay denied."""
    statements = _statements()
    refreshes = [n for n in wp.needs() if n.key == "iam:UpdateAssumeRolePolicy"]
    assert {n.stage for n in refreshes} == {"iam", "codebuild"}
    assert len(refreshes) == 3  # execution + gateway (iam stage), codebuild
    assert all(dict(n.tags).get("launchpad:workspace") for n in refreshes), "tags declared"
    for region in (HUB_REGION, OTHER_REGION):
        for need in refreshes:
            verdict = _evaluate(statements, need, _render(need, region))
            assert verdict.allowed and verdict.by == "IamAdoptWorkspaceRoles", (need.label, region)
        for base in ("launchpad-gateway-role", "launchpad-codebuild-role",
                     "launchpad-agent-execution-role"):
            own = _role_arn(f"{base}-{region}-{ENV_NAME}")
            assert ev.evaluate(statements, "iam:UpdateAssumeRolePolicy", own,
                               resource_tags=WORKSPACE_TAGS, context=BOUNDED).allowed, base
            # the tag is one the hub can put on a role of these names itself; the
            # boundary is not — a role without it is not re-trusted
            assert not ev.evaluate(statements, "iam:UpdateAssumeRolePolicy", own,
                                   resource_tags=WORKSPACE_TAGS).allowed, base
            for foreign in (f"{base}-{region}", f"{base}-{region}-zz"):
                assert not ev.evaluate(statements, "iam:UpdateAssumeRolePolicy",
                                       _role_arn(foreign),
                                       resource_tags=WORKSPACE_TAGS).allowed, foreign
    granting = {s.sid for s in statements if s.effect == "Allow"
                and "iam:updateassumerolepolicy" in {a.lower() for a in s.actions}}
    assert granting == {"IamAdoptAgentRoles", "IamAdoptWorkspaceRoles"}
    for role in ("launchpad-memory-admin-cn-northwest-1", "launchpad-cn-ops-cn-northwest-1",
                 f"launchpad-memory-admin-cn-northwest-1-{ENV_NAME}",
                 f"launchpad-cn-ops-cn-northwest-1-{ENV_NAME}",
                 "launchpad-workspace-role"):
        assert not ev.evaluate(statements, "iam:UpdateAssumeRolePolicy", _role_arn(role),
                               resource_tags=WORKSPACE_TAGS).allowed, role


def test_the_hubs_cdk_made_twins_are_denied_the_trust_refresh_by_iam_itself():
    """The CDK stack's `launchpad-gateway-role-<region>-<env>` / `launchpad-agent-execution-
    role-<region>-<env>` carry `launchpad:managed` only: the name patterns match, the
    `launchpad:workspace` Condition does not — DENIED by IAM, not only by
    `workspace_iam.ensure_role`'s tag check. The same names tagged by the bootstrap are
    allowed; an untagged role (no tags at all) is denied; the tag's VALUE is irrelevant
    (`StringLike "*"`)."""
    statements = _statements()
    for role in (f"launchpad-gateway-role-cn-northwest-1-{ENV_NAME}",
                 f"launchpad-agent-execution-role-cn-northwest-1-{ENV_NAME}",
                 f"launchpad-codebuild-role-cn-northwest-1-{ENV_NAME}"):
        # the CDK twin carries the boundary (infra/stacks/base_stack.py) but not the tag
        twin = ev.evaluate(statements, "iam:UpdateAssumeRolePolicy", _role_arn(role),
                           resource_tags=CDK_TWIN_TAGS, context=BOUNDED)
        assert not twin.allowed and twin.by is None, (role, twin.text)
        bare = ev.evaluate(statements, "iam:UpdateAssumeRolePolicy", _role_arn(role),
                           context=BOUNDED)
        assert not bare.allowed, (role, bare.text)
        ours = ev.evaluate(statements, "iam:UpdateAssumeRolePolicy", _role_arn(role),
                           resource_tags={"launchpad:workspace": "any-value-at-all"},
                           context=BOUNDED)
        assert ours.allowed and ours.by == "IamAdoptWorkspaceRoles", (role, ours.text)
    # the other actions of the adopt path carry no tag Condition — it narrows the trust
    # WRITE only: the reads and the tag by name, the inline policy by the role's boundary
    gateway = _role_arn(f"launchpad-gateway-role-cn-northwest-1-{ENV_NAME}")
    for action, sid in (("iam:GetRole", "IamReadLaunchpadRoles"),
                        ("iam:ListRoleTags", "IamReadLaunchpadRoles"),
                        ("iam:TagRole", "IamTagHostMadeRoles")):
        verdict = ev.evaluate(statements, action, gateway)
        assert verdict.allowed and verdict.by == sid, (action, verdict.text)
    bounded = ev.evaluate(statements, "iam:PutRolePolicy", gateway,
                          context={ev.PERMISSIONS_BOUNDARY: BOUNDARY})
    assert bounded.allowed and bounded.by == "IamWriteBoundedRolePolicies", bounded.text
    # ... and a role of that name WITHOUT the boundary takes no policy from this host
    assert not ev.evaluate(statements, "iam:PutRolePolicy", gateway).allowed


def test_the_per_agent_roles_need_their_own_tag():
    """`agent_iam.ensure_role` tags `launchpad-agent-<name>-<id8>[-env]` with
    `launchpad:agent-id` in its CreateRole call; `IamAdoptAgentRoles` keeps the per-agent
    pattern under THAT tag's Condition, so the CDK execution role — which the `launchpad-agent-*`
    glob also matches — is denied through this statement too."""
    statements = _statements()
    agent_role = _role_arn("launchpad-agent-hr-helpdesk-0123abcd-t1")
    agent_tags = {"launchpad:agent-id": "ag_0123abcd", "launchpad:managed": "true"}
    ours = ev.evaluate(statements, "iam:UpdateAssumeRolePolicy", agent_role,
                       resource_tags=agent_tags, context=BOUNDED)
    assert ours.allowed and ours.by == "IamAdoptAgentRoles", ours.text
    # ... and only under the boundary: the tag alone is one the hub can write
    assert not ev.evaluate(statements, "iam:UpdateAssumeRolePolicy", agent_role,
                           resource_tags=agent_tags).allowed
    assert not ev.evaluate(statements, "iam:UpdateAssumeRolePolicy", agent_role,
                           resource_tags=agent_tags,
                           context={ev.PERMISSIONS_BOUNDARY: BOUNDARY + "-other"}).allowed
    assert not ev.evaluate(statements, "iam:UpdateAssumeRolePolicy", agent_role).allowed
    assert not ev.evaluate(statements, "iam:UpdateAssumeRolePolicy", agent_role,
                           resource_tags=CDK_TWIN_TAGS).allowed
    # a workspace-tagged role under the per-agent pattern is NOT the per-agent statement's
    assert not ev.evaluate(statements, "iam:UpdateAssumeRolePolicy", agent_role,
                           resource_tags=WORKSPACE_TAGS).allowed
    cdk_exec = _role_arn("launchpad-agent-execution-role-cn-northwest-1")
    assert not ev.evaluate(statements, "iam:UpdateAssumeRolePolicy", cdk_exec,
                           resource_tags=CDK_TWIN_TAGS).allowed


def test_evaluator_models_a_resource_tag_condition_and_refuses_the_rest():
    """`StringLike` / `StringEquals` on `iam:ResourceTag/<key>` — ANDed within a
    statement, a missing key is false, globs are case-sensitive; any other operator or key is a
    `NotImplementedError`, never a silent allow."""
    like = ev.Condition("StringLike", "iam:ResourceTag/launchpad:workspace", ("*",))
    equals = ev.Condition("StringEquals", "iam:ResourceTag/launchpad:managed", ("true",))
    s = ev.Statement("S", "Allow", ("iam:UpdateAssumeRolePolicy",), ("arn:aws-cn:iam::1:role/x",),
                     (like, equals))
    arn = "arn:aws-cn:iam::1:role/x"
    both = {"launchpad:workspace": "w", "launchpad:managed": "true"}
    assert ev.evaluate([s], "iam:UpdateAssumeRolePolicy", arn, resource_tags=both).by == "S"
    assert not ev.evaluate([s], "iam:UpdateAssumeRolePolicy", arn,
                           resource_tags={"launchpad:workspace": "w"}).allowed  # ANDed
    assert not ev.evaluate([s], "iam:UpdateAssumeRolePolicy", arn,
                           resource_tags={"launchpad:managed": "true"}).allowed  # missing key
    assert not ev.evaluate([s], "iam:UpdateAssumeRolePolicy", arn,
                           resource_tags={"launchpad:workspace": "w", "launchpad:managed": "True"}
                           ).allowed  # case-sensitive
    assert not ev.evaluate([s], "iam:UpdateAssumeRolePolicy", arn).allowed
    prefix = ev.Condition("StringLike", "iam:ResourceTag/env", ("t?",))
    assert ev.condition_holds(prefix, {"env": "t1"})
    assert not ev.condition_holds(prefix, {"env": "t10"})
    with pytest.raises(NotImplementedError):
        ev._conditions({"ArnLike": {"aws:SourceArn": "x"}})
    with pytest.raises(NotImplementedError):
        ev._conditions({"StringLike": {"aws:RequestTag/x": "*"}})
    with pytest.raises(NotImplementedError):  # the set operator is modelled for aws:TagKeys only
        ev._conditions({"ForAllValues:StringEquals": {"aws:RequestTag/x": "*"}})
    # the template's own statements parse (the rendered role has exactly these conditional ones)
    # the two request-context keys: StringEquals, and a request without the key fails
    boundary = ev.Condition("StringEquals", ev.PERMISSIONS_BOUNDARY, ("arn:b",))
    create = ev.Statement("C", "Allow", ("iam:CreateRole",), (arn,), (boundary,))
    assert ev.evaluate([create], "iam:CreateRole", arn,
                       context={ev.PERMISSIONS_BOUNDARY: "arn:b"}).by == "C"
    assert not ev.evaluate([create], "iam:CreateRole", arn).allowed
    assert not ev.evaluate([create], "iam:CreateRole", arn,
                           context={ev.PERMISSIONS_BOUNDARY: "arn:other"}).allowed
    assert not ev.evaluate([create], "iam:CreateRole", arn,
                           context={ev.PASSED_TO_SERVICE: "arn:b"}).allowed
    with pytest.raises(NotImplementedError):
        ev._conditions({"StringLike": {ev.PERMISSIONS_BOUNDARY: "*"}})
    with pytest.raises(NotImplementedError):
        ev._conditions({"StringNotEquals": {ev.PASSED_TO_SERVICE: "x"}})
    # the KMS keys: the use by StringEquals only, the key's aliases by the set operator only
    with pytest.raises(NotImplementedError):
        ev._conditions({"StringLike": {ev.KMS_USE: "coa-*"}})
    with pytest.raises(NotImplementedError):
        ev._conditions({"StringEquals": {ev.KEY_ALIASES: "alias/x"}})
    with pytest.raises(NotImplementedError):
        ev._conditions({"ForAnyValue:StringEquals": {"kms:EncryptionContext:lp:agt": "x"}})
    boundary_condition = (ev.Condition("StringEquals", ev.PERMISSIONS_BOUNDARY, (BOUNDARY,)),)
    conditional = {s.sid: s.conditions for s in _statements() if s.conditions}
    assert conditional == {
        "IamCreateBoundedRoles": boundary_condition,
        "IamWriteBoundedRolePolicies": boundary_condition,
        "IamPassHostMadeRoles": (ev.Condition("StringEquals", ev.PASSED_TO_SERVICE, tuple(
            f"{service}.{suffix}" for service in ("bedrock-agentcore", "lambda", "codebuild")
            for suffix in ("amazonaws.com", "amazonaws.com.cn"))),),  # cn-lint: allow
        "IamAdoptAgentRoles": (
            ev.Condition("StringLike", "iam:ResourceTag/launchpad:agent-id", ("*",)),
            *boundary_condition),
        "IamAdoptWorkspaceRoles": (
            ev.Condition("StringLike", "iam:ResourceTag/launchpad:workspace", ("*",)),
            *boundary_condition),
        # where a function is attached to the network: a code evaluator in no VPC, the
        # interceptor in the two private subnets the stack was given, behind its own group
        "LambdaEvaluatorsNotInAVpc": (ev.Condition("Null", ev.LAMBDA_VPC, ("false",)),),
        "LambdaOnlyInTheInterceptorSubnets": (ev.Condition(
            "ForAnyValue:StringNotEquals", ev.LAMBDA_SUBNETS,
            tuple(ev.REQUIRED_PARAMETER_STAND_INS["PrivateSubnetIds"].split(","))),),
        "LambdaOnlyBehindTheInterceptorSecurityGroup": (ev.Condition(
            "ForAnyValue:StringNotEquals", ev.LAMBDA_GROUPS,
            (ev.RESOURCE_STAND_INS["PolicyInterceptorSecurityGroup"],)),),
        # the data volume's record: every tag key of the request is this one
        "DataVolumeFormattedRecord": (
            ev.Condition("ForAllValues:StringEquals", "aws:TagKeys", ("launchpad:formatted",)),),
        # the data service's key: for the one use, on a key carrying this environment's alias
        "EncryptUserTokensForTheDataService": (
            ev.Condition("StringEquals", ev.KMS_USE, ("coa-user-token/1",)),
            ev.Condition("ForAnyValue:StringEquals", ev.KEY_ALIASES,
                         (f"alias/launchpad-coa-user-token-{ENV_NAME}",)),),
    }


# ---------------------------------------------------------------------------
# the contract — the hub's OTHER region
# ---------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True, raises=AssertionError,
    reason="the ops policy pins its ECR, CodeBuild, Secrets Manager and "
           "CloudTrail statements to ${AWS::Region} (the stack's region), so a same-account "
           "workspace in the hub's other region is denied at validate-access "
           "(ecr DescribeRepositories) and would be denied again "
           "at model-credential (Identity's secret), storage and codebuild. No parameter "
           "lifts it: the switch that made the host an administrator was removed",
)
def test_other_region_bootstrap_is_grantable_under_the_default_parameters():
    assert _denied(OTHER_REGION, include_degrading=False, include_conditional=False) == []


def test_other_region_denials_are_the_region_pinned_statements():
    """The other-region pin's positive twin: EVERY unconditional denial in the other region is a
    statement whose resource ARN carries `${AWS::Region}` — ECR (the by-name probe and the
    storage stage's describe), CodeBuild (the by-name probe, the foreign-resource check and the
    project update) and Secrets Manager (AgentCore Identity's secret, authorised against the
    caller). Names them so the operator reads the list the test does."""
    denied = _denied_keys(OTHER_REGION, include_degrading=False, include_conditional=False)
    assert denied == {
        ("validate-access", "ecr:DescribeRepositories"),
        ("validate-access", "codebuild:BatchGetProjects"),
        ("model-credential", "secretsmanager:CreateSecret"),
        ("model-credential", "secretsmanager:PutSecretValue"),
        ("model-credential", "secretsmanager:UpdateSecret"),
        ("model-credential", "secretsmanager:DescribeSecret"),
        ("model-credential", "secretsmanager:TagResource"),
        ("storage", "ecr:DescribeRepositories"),
        ("codebuild", "codebuild:BatchGetProjects"),
        ("codebuild", "codebuild:UpdateProject"),
    }
    # the first probe IAM refuses is the first the stage issues (ecr before codebuild)
    first = next(
        (need, v) for need, v in _verdicts(OTHER_REGION, include_implicit=False)
        if need.stage == "validate-access" and not v.allowed
    )
    assert first[0].key == "ecr:DescribeRepositories"
    assert _render(first[0], OTHER_REGION).endswith(
        f":ecr:{OTHER_REGION}:{ACCOUNT}:repository/launchpad-agents-{ENV_NAME}")


def test_other_region_degrading_needs_that_are_denied_are_named_too():
    """The needs of the stages that degrade instead of failing (the registry default import,
    Transaction Search, the policy decision log) that the scoped policy denies in the other
    region — listed so the degrade detail an operator will see is expected. Today: none."""
    unconditional = _denied_keys(OTHER_REGION, include_conditional=False)
    degrading = {
        (n.stage, n.key) for n, v in _verdicts(OTHER_REGION, include_conditional=False)
        if not v.allowed and n.degrades
    }
    assert degrading == set()
    assert degrading <= unconditional


def test_the_ssm_core_policy_covers_the_model_credential_parameter_read_in_both_regions():
    """`AmazonSSMManagedInstanceCore` grants `ssm:GetParameter` / `GetParameters`
    on `*`, so the model-credential stage's registry pass is allowed even where the
    scoped `ReadLaunchpadSecretParameters` statement is region-pinned — the ONLY SSM need the
    bootstrap has, and the reason no SSM row appears in the other-region denials above."""
    [need] = [n for n in wp.needs() if n.key == "ssm:GetParameter"]
    assert need.source.endswith(" → model_credential.ensure_registry_credentials")
    for region in (HUB_REGION, OTHER_REGION):
        resource = _render(need, region)
        verdict = ev.evaluate(_statements(), need.key, resource)
        assert verdict.allowed, (region, verdict.text)
    # in the hub region the scoped statement matches first (listed before the managed policy)
    hub = ev.evaluate(_statements(), need.key,
                      _render(need, HUB_REGION))
    assert hub.by == "ReadLaunchpadSecretParameters"
    other = ev.evaluate(_statements(), need.key,
                        _render(need, OTHER_REGION))
    assert other.by == ev.SSM_CORE_SID


def test_the_host_may_encrypt_a_persons_token_for_the_data_service_and_do_nothing_else_with_a_key():
    """Contract amendment 20 (`services/coa_data_seal.py`): before the hub seals a person's
    COA token for the gateway it encrypts it under the data service's KMS key. The host's
    half of that grant is ONE statement — `kms:Encrypt`, for the one use (`lp:use` of the
    encryption context), on a key that carries this environment's alias. It cannot decrypt
    what it encrypted, cannot ask for a data key or a grant, and cannot use another
    environment's key or a key for another use."""
    statements = _statements()
    key = f"arn:{PARTITION}:kms:{HUB_REGION}:{ACCOUNT}:key/11111111-2222-4333-8444-555555555555"
    own = {ev.KMS_USE: "coa-user-token/1",
           ev.KEY_ALIASES: (f"alias/launchpad-coa-user-token-{ENV_NAME}",)}
    verdict = ev.evaluate(statements, "kms:Encrypt", key, context=own)
    assert verdict.allowed and verdict.by == "EncryptUserTokensForTheDataService"
    # a key with several aliases is this environment's when one of them is
    assert ev.evaluate(statements, "kms:Encrypt", key, context={
        **own, ev.KEY_ALIASES: ("alias/something-else", *own[ev.KEY_ALIASES])}).allowed
    for what, context in {
        "another use": {**own, ev.KMS_USE: "coa-user-token/2"},
        "no encryption context": {ev.KEY_ALIASES: own[ev.KEY_ALIASES]},
        "another environment's key": {**own, ev.KEY_ALIASES: (
            f"alias/launchpad-coa-user-token-not{ENV_NAME}",)},
        "a key without an alias": {ev.KMS_USE: own[ev.KMS_USE]},
        "an alias of AWS's own": {**own, ev.KEY_ALIASES: ("alias/aws/ssm",)},
    }.items():
        assert not ev.evaluate(statements, "kms:Encrypt", key, context=context).allowed, what
    for action in ("kms:Decrypt", "kms:GenerateDataKey", "kms:GenerateDataKeyWithoutPlaintext",
                   "kms:ReEncryptFrom", "kms:ReEncryptTo", "kms:CreateGrant", "kms:PutKeyPolicy",
                   "kms:ScheduleKeyDeletion", "kms:DisableKey", "kms:CreateAlias",
                   "kms:UpdateAlias"):
        assert not ev.evaluate(statements, action, key, context=own).allowed, action
    # and no alias of this name can be put on another key by the host itself
    alias = f"arn:{PARTITION}:kms:{HUB_REGION}:{ACCOUNT}:alias/launchpad-coa-user-token-{ENV_NAME}"
    for action in ("kms:CreateAlias", "kms:UpdateAlias", "kms:DeleteAlias"):
        assert not ev.evaluate(statements, action, alias).allowed, action


def test_the_console_host_may_write_and_delete_provider_key_parameters():
    """The console's own IAM needs (not a bootstrap stage): a model-provider API key typed in
    the console is written / tagged / read back / deleted on
    `parameter/launchpad-*-<EnvName>-api-key` in
    the HUB region. Every need is grantable under the default parameters and the writes are
    granted by the `SsmWriteLaunchpadSecretParameters` statement — by name, so a renamed or
    dropped statement is caught here and not on a running host (502 `model_provider.
    ssm_write_failed` names the same Sid)."""
    statements = _statements()
    by_sid = {}
    for need in wp.CONSOLE_NEEDS:
        resource = _render(need, HUB_REGION)
        verdict = ev.evaluate(statements, need.key, resource)
        assert verdict.allowed, (need.label, verdict.text)
        by_sid[need.action] = verdict.by
    assert by_sid["PutParameter"] == "SsmWriteLaunchpadSecretParameters"
    assert by_sid["DeleteParameter"] == "SsmWriteLaunchpadSecretParameters"
    assert by_sid["AddTagsToResource"] == "SsmWriteLaunchpadSecretParameters"
    assert by_sid["GetParameter"] == "ReadLaunchpadSecretParameters"  # the read grant
    # the write grant covers the key family only — the console password parameter stays
    # read-only for the host (its name does not match the pattern)
    password = f"arn:{PARTITION}:ssm:{HUB_REGION}:{ACCOUNT}:parameter/launchpad-console-password"
    assert not ev.evaluate(statements, "ssm:PutParameter", password).allowed
    # … and it covers THIS environment's family only: the same needs rendered for another
    # environment — `launchpad-<provider>-api-key` without a suffix, or a named one's —
    # are not writable, taggable or deletable from this host. (Reads are a different matter:
    # `AmazonSSMManagedInstanceCore` grants `ssm:GetParameter` on `*`, see the test above.)
    for other in ("launchpad-ppio-api-key", f"launchpad-ppio-not{ENV_NAME}-api-key",
                  "launchpad-modelgw-api-key"):
        foreign = f"arn:{PARTITION}:ssm:{HUB_REGION}:{ACCOUNT}:parameter/{other}"
        for action in ("ssm:PutParameter", "ssm:DeleteParameter", "ssm:AddTagsToResource"):
            assert not ev.evaluate(statements, action, foreign).allowed, (action, other)
    own = f"arn:{PARTITION}:ssm:{HUB_REGION}:{ACCOUNT}:parameter/launchpad-ppio-{ENV_NAME}-api-key"
    for action in ("ssm:PutParameter", "ssm:DeleteParameter", "ssm:AddTagsToResource"):
        assert ev.evaluate(statements, action, own).by == "SsmWriteLaunchpadSecretParameters"
    # and every console need names the same resource shape the bootstrap's SSM read does
    assert {n.resource for n in wp.CONSOLE_NEEDS} == {
        n.resource for n in wp.needs() if n.key == "ssm:GetParameter"}


def test_the_policy_interceptor_stage_is_granted_in_the_hub_region():
    """Every call of the hub-only `policy-interceptor` stage is allowed by the
    least-privilege role, each by the statement written for it."""
    statements = _statements()
    by = {}
    for need in wp.INTERCEPTOR_NEEDS:
        resource = _render(need, HUB_REGION)
        verdict = _evaluate(statements, need, resource)
        assert verdict.allowed, (need.label, verdict.text)
        by[(need.key, need.resource)] = verdict.by
        if need.boundary or need.passed_to:
            # without what the code sends — the boundary, the service — IAM refuses
            assert not ev.evaluate(statements, need.key, resource).allowed, need.label
    lambda_sids = {v for (k, _r), v in by.items() if k.startswith("lambda:")}
    assert lambda_sids == {"LambdaForPolicyInterceptor"}
    assert {v for (k, _r), v in by.items() if k.startswith("ec2:")} == {
        "Ec2DescribeForPolicyInterceptorVpc"}
    # the function grant is not a wildcard over other functions, and never Invoke / Delete
    other = f"arn:{PARTITION}:lambda:{HUB_REGION}:{ACCOUNT}:function:someone-else"
    assert not ev.evaluate(statements, "lambda:UpdateFunctionCode", other).allowed
    own = (f"arn:{PARTITION}:lambda:{HUB_REGION}:{ACCOUNT}:function:"
           f"launchpad-policy-interceptor-{ENV_NAME}")
    assert by and not ev.evaluate(statements, "lambda:DeleteFunction", own).allowed
    # this environment's function, by name: another environment's interceptor is not
    # this host's to update (its code decides that environment's tool calls)
    for foreign in ("launchpad-policy-interceptor", "launchpad-policy-interceptor-zz",
                    f"launchpad-policy-interceptor-{ENV_NAME}x"):
        arn = f"arn:{PARTITION}:lambda:{HUB_REGION}:{ACCOUNT}:function:{foreign}"
        assert not ev.evaluate(statements, "lambda:UpdateFunctionCode", arn).allowed, foreign
    assert ev.evaluate(statements, "lambda:UpdateFunctionCode", own).allowed
    # and it is attached to the two private subnets the stack was given and the security
    # group the stack made for it, to no other
    subnets = tuple(ev.REQUIRED_PARAMETER_STAND_INS["PrivateSubnetIds"].split(","))
    group = (ev.RESOURCE_STAND_INS["PolicyInterceptorSecurityGroup"],)

    def placed(subnet_ids, group_ids):
        return ev.evaluate(statements, "lambda:CreateFunction", own, context={
            ev.LAMBDA_VPC: "vpc-0", ev.LAMBDA_SUBNETS: subnet_ids, ev.LAMBDA_GROUPS: group_ids})

    assert placed(subnets, group).allowed
    assert placed((subnets[0], "subnet-0eeeeeeeeeeeeeeee"), group).by == (
        "LambdaOnlyInTheInterceptorSubnets")
    assert placed(subnets, ("sg-0ffffffffffffffff",)).by == (
        "LambdaOnlyBehindTheInterceptorSecurityGroup")
    # no parameter takes the two denials away: the template has no switch for them
    assert "PolicyInterceptorNetwork" not in TEMPLATE["Parameters"]


def test_no_parameter_makes_the_host_an_administrator():
    """No parameter attaches the AWS-managed administrator policy, under which every need
    would be allowed and nothing in the scoped role — or in the boundary of the roles it
    makes — would mean anything: the role's statements are the same whatever the
    parameters, the one managed policy is the SSM agent's, and the other region stays
    denied (the strict pin above) until the scoped statements are written for both."""
    assert not [name for name in TEMPLATE["Parameters"] if "admin" in name.lower()]
    with pytest.raises(KeyError):
        ev.template_scope(TEMPLATE, region=HUB_REGION, account=ACCOUNT, partition=PARTITION,
                          parameters={"HubAdminAccess": "true"})
    statements = _statements()
    assert not [s.sid for s in statements if s.effect == "Allow" and "*" in s.actions]
    managed = [s.sid for s in statements if "AWS managed" in s.sid]
    assert managed == [ev.SSM_CORE_SID]
    with pytest.raises(NotImplementedError):  # the evaluator models no other managed policy
        template = {**TEMPLATE, "Resources": {"R": {"Type": "AWS::IAM::Role", "Properties": {
            "ManagedPolicyArns": ["arn:aws-cn:iam::aws:policy/AdministratorAccess"]}}}}
        ev.instance_role_statements(template, ev.template_scope(
            TEMPLATE, region=HUB_REGION, account=ACCOUNT, partition=PARTITION))
    assert _denied(OTHER_REGION, include_degrading=False, include_conditional=False) != []


def test_the_host_may_record_formatting_on_its_own_data_volume_and_nothing_else():
    """infra/ec2/data-volume.sh writes ONE tag on ONE volume (the record that tells a new
    data volume from a damaged one). Evaluated against the rendered instance role: that
    call is allowed; another key, another volume, removing a tag are not."""
    region, account = "cn-northwest-1", "111122223333"
    template = ev.load_template()
    scope = ev.template_scope(
        template, region=region, account=account, partition="aws-cn", parameters={},
    )
    statements = ev.instance_role_statements(template, scope)
    own = ev.REQUIRED_PARAMETER_STAND_INS["DataVolumeId"]
    volume = f"arn:aws-cn:ec2:{region}:{account}:volume/{own}"
    other = f"arn:aws-cn:ec2:{region}:{account}:volume/vol-0fedcba9876543210"

    def tag(resource, *keys, action="ec2:CreateTags"):
        return ev.evaluate(statements, action, resource, request_tag_keys=keys)

    assert tag(volume, "launchpad:formatted").by == "DataVolumeFormattedRecord"
    assert tag(volume, "launchpad:formatted").allowed
    # not the tags that say whose volume it is, not two keys at once, not another volume
    assert not tag(volume, "launchpad:env").allowed
    assert not tag(volume, "launchpad:formatted", "launchpad:env").allowed
    assert not tag(other, "launchpad:formatted").allowed
    assert not tag(f"arn:aws-cn:ec2:{region}:{account}:instance/i-0123456789abcdef0",
                   "launchpad:formatted").allowed
    assert not tag(volume, "launchpad:formatted", action="ec2:DeleteTags").allowed
    # reading volumes takes no resource-level permission
    assert ev.evaluate(statements, "ec2:DescribeVolumes", "*").by == "DataVolumeRead"
    for action in ("ec2:DeleteVolume", "ec2:DetachVolume", "ec2:AttachVolume", "ec2:ModifyVolume"):
        assert not ev.evaluate(statements, action, volume).allowed, action
