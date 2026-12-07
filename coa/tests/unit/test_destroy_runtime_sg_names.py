# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Every security group the stacks keep for AgentCore is one the teardown looks for.

`retainAgentCoreSecurityGroup` (infra/lib/utils/agentcore-teardown.ts) keeps a runtime's
security group when its stack is deleted, because AgentCore holds it for hours.
scripts/destroy.sh deletes such a group afterwards, and finds it by name: the stack's
name and the group's logical id. A group added to a stack and not to that list
(the service runtimes' `McpServiceSG`, say) leaves the network stack in
DELETE_FAILED after 41 minutes.

The three places that hold the list are compared with the infra sources here, so a
group added to a stack fails this test until the teardown knows it.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_STACKS = {
    "serve": _ROOT / "infra/lib/stacks/services/serve-stack.ts",
    "mcp": _ROOT / "infra/lib/stacks/services/mcp-stack.ts",
}
_FILTER = re.compile(r'--filters "Name=group-name,Values=([^"]+)"')


def _retained() -> set[tuple[str, str]]:
    """(stack suffix, logical id) of every group a stack hands to retainAgentCoreSecurityGroup."""
    found = set()
    for suffix, source in _STACKS.items():
        text = source.read_text()
        for variable in re.findall(r"retainAgentCoreSecurityGroup\((\w+)\)", text):
            declared = re.search(rf"const {variable} = new ec2\.SecurityGroup\(\s*this,\s*\"(\w+)\"", text)
            assert declared, f"{source.name}: cannot find where {variable} is created"
            found.add((suffix, declared.group(1)))
    return found


def _callers_of_retain() -> set[str]:
    return {
        path.name
        for path in (_ROOT / "infra/lib").rglob("*.ts")
        if "retainAgentCoreSecurityGroup(" in path.read_text() and path.name != "agentcore-teardown.ts"
    }


def test_only_the_two_stacks_read_here_keep_a_group_for_agentcore() -> None:
    assert _callers_of_retain() == {source.name for source in _STACKS.values()}


def test_the_groups_the_stacks_keep_are_the_ones_from_the_real_teardown() -> None:
    assert _retained() == {("serve", "AgentCoreSG"), ("mcp", "McpSG"), ("mcp", "McpServiceSG")}


@pytest.mark.parametrize("script", ["destroy.sh", "check-teardown-pending.sh"])
def test_the_scripts_look_for_every_kept_group_by_its_stack_and_logical_id(script: str) -> None:
    match = _FILTER.search((_ROOT / "scripts" / script).read_text())
    assert match, f"{script} no longer looks the runtime security groups up by name"
    patterns = set(match.group(1).split(","))
    assert patterns == {f"${{STACK_PREFIX}}-{suffix}-{logical}*" for suffix, logical in _retained()}


def test_a_stack_that_fails_on_a_kept_group_is_retried_without_it() -> None:
    spec = importlib.util.spec_from_file_location("teardown_failures", _ROOT / "scripts/lib/teardown_failures.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert set(module.RUNTIME_SG_LOGICAL_PREFIXES) == {logical for _, logical in _retained()}
    for _, logical in _retained():
        resource = {
            "ResourceType": "AWS::EC2::SecurityGroup",
            "LogicalResourceId": f"{logical}1A2B3C4D",
            "PhysicalResourceId": "sg-0123",
            "ResourceStatusReason": "resource sg-0123 has a dependent object",
        }
        assert module.classify(resource, set()) == "retain-runtime-sg"
