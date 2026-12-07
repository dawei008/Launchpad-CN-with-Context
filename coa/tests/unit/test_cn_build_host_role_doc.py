# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The build host's role in docs/cn/interfaces/dev-setup.md §6.5 lists what the deploy path really calls.

The policy there was derived by reading the scripts. A new ``aws`` call on the
deploy path that the document does not account for fails here, so that the
policy is looked at again before a build host stops on AccessDenied.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_DOC = (_ROOT / "docs" / "cn" / "interfaces" / "dev-setup.md").read_text()
_SECTION = _DOC[_DOC.index("### 6.5 The build host's role") :]

# Every script `deploy.sh` sources or runs, directly or through another one, found by
# walking the `scripts/...` paths in their commands -> why it is on the deploy path.
# Following only what is sourced would miss the check scripts preflight starts as
# child processes; `_reached` walks instead of listing.
_DEPLOY_PATH = {
    "scripts/deploy.sh": "the entry point",
    "scripts/preflight-deploy.sh": "run by deploy.sh",
    "scripts/cn_deploy_config.py": "run by deploy.sh",
    "scripts/lib/deploy_target.py": "run by deploy.sh, preflight and cn_deploy_config.py; git only, no AWS call",
    "scripts/lib/cn_external_idp.py": "imported by cn_deploy_config.py; no AWS call (when the config of a deployment "
    "with an external identity provider is built, by hand before phase 1, it reads that provider's discovery "
    "document over HTTPS; deploy.sh's checks do not)",
    "scripts/cn_deploy_blockers.py": "run by deploy.sh; no AWS call",
    "scripts/lib/kept_resources.py": "run by deploy.sh; reads this host's record of kept resources, no AWS call",
    "scripts/cn_image_context_check.py": "run through image-inputs.sh; no AWS call",
    "scripts/check-teardown-pending.sh": "run by preflight",
    "scripts/check-vpc-limit.sh": "run by preflight",
    "scripts/check-tool-version.sh": "run by preflight; no AWS call",
    "scripts/check-java-version.sh": "run by preflight; no AWS call",
    "scripts/smithy-fingerprint.sh": "run by preflight; no AWS call",
    "scripts/smithy-generate.sh": "named by smithy-fingerprint.sh; run by preflight's `make generate` when stale",
    "scripts/lib/cdk-context.sh": "sourced",
    "scripts/lib/container-engine.sh": "sourced",
    "scripts/lib/deployment-switches.sh": "sourced",
    "scripts/lib/image-inputs.sh": "sourced",
    "scripts/lib/resolve-region.sh": "sourced",
    # Named in image-inputs.sh as paths of image inputs, never run by it; no AWS call either.
    "scripts/uv_lock_constraints.py": "a path in a list, not run",
    "scripts/image_import_check.py": "a path in a list, not run",
    "scripts/pip_sbom_check.py": "a path in a list, not run",
}
# Sourced by a path relative to the sourcing library, which the walk does not follow.
_SOURCED_BY_RELATIVE_PATH = ("scripts/lib/partition.sh", "scripts/lib/deployment-switches.sh")

# `aws <service> <operation>` as the scripts write it -> how §6.5 accounts for it:
# the IAM actions in the policy, or () for a call the section says needs no statement.
_ACCOUNTED: dict[tuple[str, str], tuple[str, ...]] = {
    ("cloudformation", "describe-stacks"): ("cloudformation:DescribeStacks",),
    ("cloudformation", "list-stack-resources"): ("cloudformation:ListStackResources",),
    # coa_query_trace_guard: only when the trace history is being turned on over no table in the stack.
    ("dynamodb", "describe-table"): ("dynamodb:DescribeTable",),
    ("ssm", "get-parameter"): ("ssm:GetParameter",),
    ("ssm", "put-parameter"): (),  # cn_deploy_config.py --write: the "other scripts" table
    ("lambda", "get-account-settings"): ("lambda:GetAccountSettings",),
    ("iam", "get-role"): ("iam:GetRole",),
    # check-vpc-limit.sh: the operation is a variable, one of the three in its table of quotas.
    ("ec2", '"$describe_command"'): ("ec2:DescribeVpcs", "ec2:DescribeInternetGateways", "ec2:DescribeAddresses"),
    ("service-quotas", "get-service-quota"): ("servicequotas:GetServiceQuota",),
    ("ec2", "describe-security-groups"): ("ec2:DescribeSecurityGroups",),  # check-teardown-pending.sh
    ("codeartifact", "get-authorization-token"): (),  # smithy-generate.sh: with CODEARTIFACT_MAVEN_URL only
    ("sts", "get-caller-identity"): (),  # needs no permission
    ("configure", "get"): (),  # reads the local configuration, no API call
}

_SCRIPT_PATH = re.compile(r"scripts/((?:lib/)?[A-Za-z0-9_-]+\.(?:sh|py))")
# The operation is a word or, in one script, a quoted variable.
_SHELL_CALL = re.compile(r"\baws ([a-z][a-z0-9-]*) ([a-z][a-z0-9-]*|\"\$[a-z_]+\")")
_PYTHON_CALL = re.compile(r'_aws\(\s*"([a-z0-9-]+)",\s*"([a-z0-9-]+)"')
_MESSAGE = ("#", "echo ", "err ", "warn ", "ok ")


def _commands(name: str) -> list[str]:
    """The script's lines that are commands, not comments or hints printed for the operator."""
    lines = (_ROOT / name).read_text().splitlines()
    return [line.strip() for line in lines if not line.strip().startswith(_MESSAGE)]


def _reached() -> set[str]:
    seen: set[str] = set()
    todo = ["scripts/deploy.sh", *_SOURCED_BY_RELATIVE_PATH]
    while todo:
        name = todo.pop()
        if name in seen or not (_ROOT / name).is_file():
            continue
        seen.add(name)
        for command in _commands(name):
            todo.extend(f"scripts/{found}" for found in _SCRIPT_PATH.findall(command))
    return seen


def _calls() -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for name in sorted(_reached()):
        if name.endswith(".py"):
            found.update(_PYTHON_CALL.findall((_ROOT / name).read_text()))
            continue
        for command in _commands(name):
            found.update(_SHELL_CALL.findall(command))
    return found


def _policy() -> dict:  # type: ignore[type-arg]
    block = re.search(r"```json\n(.*?)```", _SECTION, re.S)
    assert block is not None
    # An IAM policy document with a non-ASCII character is refused by put-role-policy.
    assert block.group(1).isascii()
    return json.loads(block.group(1))


def _actions(policy: dict) -> set[str]:  # type: ignore[type-arg]
    actions: set[str] = set()
    for statement in policy["Statement"]:
        listed = statement["Action"]
        actions.update([listed] if isinstance(listed, str) else listed)
    return actions


def test_the_scripts_the_deploy_reaches_are_the_ones_the_section_was_derived_from() -> None:
    expected = set(_DEPLOY_PATH) | set(_SOURCED_BY_RELATIVE_PATH)
    assert _reached() == expected, "deploy.sh reaches another script: read it for aws calls, then dev-setup.md §6.5"
    # Every one that makes an AWS call or is started by preflight is named in the section.
    for name in ("check-teardown-pending.sh", "check-vpc-limit.sh", "smithy-generate.sh"):
        assert name in _SECTION


def test_every_aws_call_on_the_deploy_path_is_accounted_for_in_the_section() -> None:
    assert _calls() == set(_ACCOUNTED), "an aws call on the deploy path changed: review dev-setup.md §6.5"


def test_no_aws_call_is_written_in_a_form_the_walk_cannot_read() -> None:
    """`aws` followed by anything but `<service> <operation>` (an option first, a variable service) would be missed."""
    unread = []
    for name in sorted(_reached()):
        if name.endswith(".py"):
            continue
        for command in _commands(name):
            for match in re.finditer(r"(?<![\w./-])aws\s+(\S+)(?:\s+(\S+))?", command):
                if "command -v aws" in command and match.group(1).startswith(">"):
                    continue
                if not _SHELL_CALL.match(match.group(0)):
                    unread.append(f"{name}: {command}")
    assert not unread, unread


def test_the_variable_ec2_operation_is_one_of_the_three_the_section_names() -> None:
    script = (_ROOT / "scripts" / "check-vpc-limit.sh").read_text()
    rows = re.findall(r"^check_quota\s+\"[^\"]+\"\s+\S+\s+\S+\s+(describe-[a-z-]+)\s", script, re.M)
    assert rows == ["describe-vpcs", "describe-internet-gateways", "describe-addresses"]


def test_the_policy_grants_exactly_the_actions_the_calls_need_plus_the_role_assumption() -> None:
    needed = {action for actions in _ACCOUNTED.values() for action in actions}
    assert _actions(_policy()) == needed | {"sts:AssumeRole"}


def test_the_policy_names_resources_not_a_wildcard_except_where_the_action_has_none() -> None:
    for statement in _policy()["Statement"]:
        assert statement["Effect"] == "Allow"
        if statement["Resource"] == "*":
            # Lambda's account settings and EC2 Describe* accept no resource. GetServiceQuota accepts a `quota`
            # resource; it is left on `*` on purpose (the scoped form has not been run; §6.5).
            listed = statement["Action"]
            for action in [listed] if isinstance(listed, str) else listed:
                assert action == "lambda:GetAccountSettings" or action.startswith(("ec2:Describe", "servicequotas:Get"))
    text = json.dumps(_policy())
    assert "<ACCOUNT_ID>" in text and not re.search(r"\d{12}", text)
    assert "arn:aws:" not in text  # the China partition's ARNs


def test_the_app_reads_the_config_parameter_with_the_hosts_credentials() -> None:
    """Why ReadDeploymentConfig is required for the synth too. No other SDK client runs at synth in China."""
    app = (_ROOT / "infra" / "bin" / "app.ts").read_text()
    assert "new SSMClient({ region })" in app and "GetParameterCommand" in app
    clients = set(re.findall(r'from "@aws-sdk/(client-[a-z0-9-]+)"', app))
    assert clients == {"client-ssm"}
    zones = (_ROOT / "infra" / "lib" / "utils" / "agentcore-az.ts").read_text()
    restricted = zones[
        zones.index("AGENTCORE_RESTRICTED_AZ_IDS") : zones.index("};", zones.index("AGENTCORE_RESTRICTED_AZ_IDS"))
    ]
    assert re.findall(r'"([a-z0-9-]+)":', restricted) == ["us-east-1"]


# ── Resources ────────────────────────────────────────────────────────────────
# A KNOWN operation fails against a stack the policy does not name.
# So every call with a named target is pinned to the resource that admits it.

_ARN = "arn:aws-cn:{service}:{region}:<ACCOUNT_ID>:{resource}"

# Where each stack name the scripts ask about comes from. The scripts have no default prefix or
# environment; the stacks named here are those of the deployment §6.5 was written for (coa, dev).
# (script, operation, the --stack-name argument as written) -> (the line that defines it, the stack)
_STACK_TARGETS = {
    ("scripts/check-teardown-pending.sh", "describe-stacks", '"$NETWORK_STACK"'): (
        'NETWORK_STACK="${STACK_PREFIX}-network"',
        "coa-dev-network",
    ),
    ("scripts/check-vpc-limit.sh", "list-stack-resources", '"$NETWORK_STACK"'): (
        'NETWORK_STACK="$2"',  # preflight passes "<prefix>-<env>-network", asserted below
        "coa-dev-network",
    ),
    ("scripts/preflight-deploy.sh", "describe-stacks", "CDKToolkit"): ("", "CDKToolkit"),
    ("scripts/lib/cdk-context.sh", "describe-stacks", '"$TEST_STACK_NAME"'): (
        '-integ-test-databases"',  # local TEST_STACK_NAME="${SCL_PREFIX:?...}-integ-test-databases"
        "coa-integ-test-databases",
    ),
    ("scripts/lib/deployment-switches.sh", "list-stack-resources", '"$serve_stack"'): (
        'serve_stack="${prefix}-${env_name}-serve"',  # coa_query_trace_guard
        "coa-dev-serve",
    ),
    # The outputs only. The stack allocates no Elastic IP (platform/addresses does), so the script
    # does not list the stack's resources and §6.5 grants no such call: a listing added to the
    # script fails the test below until §6.5 grants it.
    ("scripts/cn_deploy_config.py", "describe-stacks", "stack"): (
        'stack = f"{args.prefix}-{args.env}-identity"',
        "coa-dev-identity",
    ),
    # The resource types and states only: does the network stack own the environment's VPC?
    ("scripts/cn_deploy_config.py", "list-stack-resources", "network_stack"): (
        'network_stack = f"{args.prefix}-{args.env}-network"',
        "coa-dev-network",
    ),
}
_STACK_ACTION = {
    "describe-stacks": "cloudformation:DescribeStacks",
    "list-stack-resources": "cloudformation:ListStackResources",
}
_SHELL_STACK_CALL = re.compile(
    r"\baws cloudformation (describe-stacks|list-stack-resources)\b(?:[^\n]|\\\n)*?--stack-name\s+(\"[^\"]*\"|\S+)"
)
_PYTHON_STACK_CALL = re.compile(
    r'_aws\(\s*"cloudformation",\s*"(describe-stacks|list-stack-resources)",\s*"--stack-name",\s*([A-Za-z_]+)'
)


def _stack_calls() -> set[tuple[str, str, str]]:
    found = set()
    for name in sorted(_reached()):
        text = (_ROOT / name).read_text()
        pattern = _PYTHON_STACK_CALL if name.endswith(".py") else _SHELL_STACK_CALL
        if not name.endswith(".py"):
            text = "\n".join(line for line in text.splitlines() if not line.strip().startswith(_MESSAGE))
        found.update((name, operation, target) for operation, target in pattern.findall(text))
    return found


def _granted(policy: dict, prefix: str) -> set[tuple[str, str]]:  # type: ignore[type-arg]
    """(action, resource) for every statement's actions of one service."""
    pairs = set()
    for statement in policy["Statement"]:
        actions = statement["Action"]
        resources = statement["Resource"]
        for action in [actions] if isinstance(actions, str) else actions:
            for resource in [resources] if isinstance(resources, str) else resources:
                if action.startswith(prefix):
                    pairs.add((action, resource))
    return pairs


def test_every_cloudformation_call_names_a_stack_and_the_test_knows_all_of_them() -> None:
    calls = _stack_calls()
    assert calls == set(_STACK_TARGETS), "a CloudFormation read on the deploy path targets another stack: §6.5"
    # No CloudFormation read without a --stack-name (it could not be scoped to a stack).
    operations = [call for call in _calls() if call[0] == "cloudformation"]
    assert sorted(operation for _, operation in operations) == sorted(_STACK_ACTION)
    for (script, _, _), (definition, _) in _STACK_TARGETS.items():
        assert definition in (_ROOT / script).read_text(), (script, definition)
    preflight = (_ROOT / "scripts" / "preflight-deploy.sh").read_text()
    assert 'check-vpc-limit.sh" "$REGION" "${SCL_PREFIX}-${DEPLOY_ENV}-network")' in preflight
    assert 'check-teardown-pending.sh" "$REGION" "$SCL_PREFIX" "$DEPLOY_ENV")' in preflight
    context = (_ROOT / "scripts" / "lib" / "cdk-context.sh").read_text()
    assert 'local TEST_STACK_NAME="${SCL_PREFIX:?' in context


def test_the_policy_admits_each_stack_read_on_exactly_the_stacks_the_scripts_ask_about() -> None:
    """Fails when a stack is missing, added, or widened to a pattern."""
    needed = {
        (
            _STACK_ACTION[operation],
            _ARN.format(service="cloudformation", region="cn-northwest-1", resource=f"stack/{stack}/*"),
        )
        for (_, operation, _), (_, stack) in _STACK_TARGETS.items()
    }
    assert _granted(_policy(), "cloudformation:") == needed


def test_the_config_parameter_the_scripts_read_is_the_one_the_policy_names() -> None:
    assert 'parameter = f"/{args.prefix}/config"' in (_ROOT / "scripts" / "cn_deploy_config.py").read_text()
    assert "`/${prefix}/config`" in (_ROOT / "infra" / "bin" / "app.ts").read_text()
    resource = _ARN.format(service="ssm", region="cn-northwest-1", resource="parameter/coa/config")
    assert _granted(_policy(), "ssm:") == {("ssm:GetParameter", resource)}


def test_the_one_table_the_scripts_describe_is_the_query_trace_table_the_policy_names() -> None:
    switches = (_ROOT / "scripts" / "lib" / "deployment-switches.sh").read_text()
    assert 'local table="${prefix}-${env_name}-query-traces"' in switches
    assert len(re.findall(r"aws dynamodb \S+", switches)) == 1
    assert 'aws dynamodb describe-table --table-name "$table" ' in switches
    resource = _ARN.format(service="dynamodb", region="cn-northwest-1", resource="table/coa-dev-query-traces")
    assert _granted(_policy(), "dynamodb:") == {("dynamodb:DescribeTable", resource)}


def test_the_roles_are_the_four_bootstrap_roles_and_the_one_service_linked_role() -> None:
    bootstrap = {
        ("sts:AssumeRole", f"arn:aws-cn:iam::<ACCOUNT_ID>:role/cdk-hnb659fds-{kind}-role-<ACCOUNT_ID>-cn-northwest-1")
        for kind in ("deploy", "file-publishing", "image-publishing", "lookup")
    }
    assert _granted(_policy(), "sts:") == bootstrap
    # The qualifier and the role names are the CDK's defaults; the app sets no other synthesizer.
    assert "DefaultStackSynthesizer" not in (_ROOT / "infra" / "bin" / "app.ts").read_text()

    preflight = (_ROOT / "scripts" / "preflight-deploy.sh").read_text()
    assert len(re.findall(r"aws iam get-role --role-name (\S+)", preflight)) == 1
    assert "aws iam get-role --role-name AWSServiceRoleForAmazonOpenSearchService " in preflight
    linked = "arn:aws-cn:iam::<ACCOUNT_ID>:role/aws-service-role/*/AWSServiceRoleForAmazonOpenSearchService"
    assert _granted(_policy(), "iam:") == {("iam:GetRole", linked)}


def test_nothing_else_in_the_policy_has_a_resource_and_no_other_service_is_granted() -> None:
    """Lambda's account settings and EC2 Describe* accept none; the quota value is left on `*` (see §6.5).

    The section names no secret and no bucket: no deploy script reads the gateway key's secret, and how the
    tree reaches the host is outside this policy.
    """
    policy = _policy()
    services = {action.split(":")[0] for action in _actions(policy)}
    assert services == {"sts", "ssm", "cloudformation", "lambda", "iam", "ec2", "servicequotas", "dynamodb"}
    for prefix in ("lambda:", "ec2:", "servicequotas:"):
        assert {resource for _, resource in _granted(policy, prefix)} == {"*"}
