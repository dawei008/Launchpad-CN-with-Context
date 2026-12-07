"""`infra/ec2/launchpad-cdk-bootstrap.yaml`: a CDK bootstrap of one environment's own.

The account's shared bootstrap lets its deploy role change and delete ANY stack of the
account and hand any template to an execution role that is an administrator by default;
a host that may assume those roles is one step from the account. This
template is the CLI's own with five things changed (the header of the file lists them), and
these tests pin the four that decide who may do what
— it is not used by any deployment yet (the header of the file says what is missing).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import yaml
from test_ec2_template import _CfnLoader, _load

EC2 = Path(__file__).resolve().parents[1] / "ec2"
PATH = EC2 / "launchpad-cdk-bootstrap.yaml"
#: the three stacks of the CDK app (infra/app.py), by name — never a pattern: the host
#: stack, the state stack and the console NLB stack are `launchpad-…-<env>` as well
CDK_STACKS = ("launchpad-base", "launchpad-memory", "launchpad-memory-domain")
STACKS = [{"Fn::Sub": "arn:${AWS::Partition}:cloudformation:${AWS::Region}:${AWS::AccountId}:"
                      f"stack/{name}-${{EnvName}}/*"} for name in CDK_STACKS]


def _template() -> dict:
    return yaml.load(PATH.read_text(encoding="utf-8"), Loader=_CfnLoader)


def _as_list(value) -> list:
    return value if isinstance(value, list) else [value]


def _deploy_statements() -> list[dict]:
    [policy] = _template()["Resources"]["DeploymentActionRole"]["Properties"]["Policies"]
    return policy["PolicyDocument"]["Statement"]


def test_it_is_derived_from_the_pinned_cli_and_says_so():
    """A CLI upgrade ships a newer bootstrap template; this file is then re-derived
    (`cdk bootstrap --show-template` of the new pin, the same five changes)."""
    cdk_cli = (EC2 / "cdk-cli.sh").read_text(encoding="utf-8")
    [pin] = re.findall(r"^LAUNCHPAD_CDK_CLI_VERSION=(\S+)$", cdk_cli, re.M)
    [minimum] = re.findall(r"^LAUNCHPAD_CDK_BOOTSTRAP_MIN_VERSION=(\d+)$", cdk_cli, re.M)
    header = PATH.read_text(encoding="utf-8").split("Description:", 1)[0]
    assert f"of aws-cdk {pin} " in header
    assert "NOT YET USED" in header
    version = _template()["Resources"]["CdkBootstrapVersion"]["Properties"]
    assert version["Name"] == {"Fn::Sub": "/cdk-bootstrap/${Qualifier}/version"}
    assert int(version["Value"]) >= int(minimum)


def test_it_never_takes_the_shared_bootstraps_names():
    template = _template()
    qualifier = template["Parameters"]["Qualifier"]
    assert "Default" not in qualifier
    [shared] = re.findall(r"^LAUNCHPAD_CDK_BOOTSTRAP_QUALIFIER=(\w+)$",
                          (EC2 / "cdk-cli.sh").read_text(encoding="utf-8"), re.M)
    rule = template["Rules"]["QualifierIsNotTheSharedOne"]["Assertions"][0]["Assert"]
    assert rule == {"Fn::Not": [{"Fn::Equals": [{"Ref": "Qualifier"}, shared]}]}
    # the same environment-name rule as the host and state templates
    assert template["Parameters"]["EnvName"]["AllowedPattern"] == (
        _load()["Parameters"]["EnvName"]["AllowedPattern"])
    assert "Default" not in template["Parameters"]["EnvName"]
    # every role and the bucket are named by the qualifier
    for name in ("DeploymentActionRole", "FilePublishingRole", "CloudFormationExecutionRole"):
        role_name = template["Resources"][name]["Properties"]["RoleName"]["Fn::Sub"]
        assert role_name.startswith("cdk-${Qualifier}-"), role_name


def test_the_deploy_role_changes_this_environments_stacks_and_no_other():
    """A stack that has a service role is changed under that role by whoever may update
    it. On `*`, the deploy role would update and delete every such stack of the account."""
    writes = {"cloudformation:CreateChangeSet", "cloudformation:DeleteChangeSet",
              "cloudformation:ExecuteChangeSet", "cloudformation:CreateStack",
              "cloudformation:UpdateStack", "cloudformation:RollbackStack",
              "cloudformation:ContinueUpdateRollback", "cloudformation:DeleteStack",
              "cloudformation:UpdateTerminationProtection",
              "cloudformation:CreateStackRefactor", "cloudformation:ExecuteStackRefactor"}
    seen = set()
    for statement in _deploy_statements():
        for action in _as_list(statement["Action"]):
            if action.startswith("cloudformation:"):
                assert statement["Resource"] == STACKS, (statement.get("Sid"), action)
                seen.add(action)
    assert seen == writes
    # exactly the stacks the CDK app declares: a fourth stack in infra/app.py fails here
    # until it is named in the bootstrap template too
    app = (EC2.parent / "app.py").read_text(encoding="utf-8")
    declared = set(re.findall(r'suffixed\(\s*"([a-z-]+)", env_name\)', app))
    assert app.count("suffixed(") == 3 and "suffixed(DOMAIN_STACK_NAME, env_name)" in app
    from stacks.memory_domain_stack import DOMAIN_STACK_NAME

    declared.add(DOMAIN_STACK_NAME)
    assert declared == set(CDK_STACKS)
    names = [entry["Fn::Sub"].split(":stack/", 1)[1].rsplit("/", 1)[0] for entry in STACKS]
    assert names == [f"{name}-${{EnvName}}" for name in CDK_STACKS]   # no wildcard in a name
    # the bootstrap stack itself, the host's own stacks and another environment's are not
    reached = {name.replace("${EnvName}", "t1") for name in names}
    for stack in ("CDKToolkit", "launchpad-base-t2", "launchpad-base", "otherproduct-x1-serve",
                  "launchpad-cn-ec2-t1", "launchpad-cn-host-state-t1",
                  "launchpad-cn-console-nlb-t1", "launchpad-cdk-bootstrap-t1"):
        assert stack not in reached, stack
    # what is left on "*" is the caller's own identity
    wide = [s.get("Sid") for s in _deploy_statements() if s["Resource"] == "*"]
    assert wide == ["CliIdentity"]
    # and no statement reaches into another account's buckets
    text = json.dumps(_deploy_statements())
    assert "PipelineCrossAccount" not in text and "kms:" not in text


def test_the_execution_role_has_no_administrator_fallback():
    template = _template()
    role = template["Resources"]["CloudFormationExecutionRole"]["Properties"]
    assert role["ManagedPolicyArns"] == {"Ref": "CloudFormationExecutionPolicies"}
    assert "Default" not in template["Parameters"]["CloudFormationExecutionPolicies"]
    assert "ExecutionPoliciesAreNamed" in template["Rules"]
    lines = PATH.read_text(encoding="utf-8").splitlines()
    code = "\n".join(line.split("#", 1)[0] for line in lines)
    assert "AdministratorAccess" not in code
    assert role["AssumeRolePolicyDocument"]["Statement"][0]["Principal"] == {
        "Service": "cloudformation.amazonaws.com"}  # cn-lint: allow — service principal
    # the deploy role passes that one role and no other
    [passing] = [s for s in _deploy_statements() if "iam:PassRole" in _as_list(s["Action"])]
    assert passing["Resource"] == {"Fn::Sub": "${CloudFormationExecutionRole.Arn}"}


def test_no_deployment_uses_it_yet():
    """The host's role names the shared qualifier's roles, and so do cdk-cli.sh and the
    deploy scripts. The day one of them learns a second qualifier this test is rewritten
    together with docs/cn/interfaces/deploy.md §14.3."""
    host = (EC2 / "launchpad-cn-ec2.yaml").read_text(encoding="utf-8")
    assert "role/cdk-hnb659fds-deploy-role-" in host and "Qualifier" not in host
    scripts = EC2.parents[1] / "scripts"
    for name in ("deploy_cn.py", "host-update.sh", "bootstrap.py"):
        assert "launchpad-cdk-bootstrap" not in (scripts / name).read_text(encoding="utf-8"), name
