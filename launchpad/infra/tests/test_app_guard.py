"""The CDK app's entry gate: nothing is synthesized for a frozen or unnamed environment.

`cdk deploy --all` deploys whatever `app.py` synthesizes, so the refusal has to happen
before a stack exists. The gate is a pure function (unit-tested with a stand-in node) and
`app.py` is also executed for real, without context, to prove it stops there.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from stacks import naming

INFRA = Path(__file__).resolve().parents[1]


class _Node:
    def __init__(self, **context):
        self._context = context

    def try_get_context(self, key):
        return self._context.get(key)


@pytest.mark.parametrize("env_name", ["v3", "n1", "lab"])
def test_a_named_environment_is_deployable(env_name):
    assert naming.require_deployable_context(_Node(env_name=env_name)) == env_name
    assert naming.env_name_from_context(_Node(env_name=env_name)) == env_name


@pytest.mark.parametrize("context,reason", [
    ({}, "env_name is empty"),
    ({"env_name": ""}, "env_name is empty"),
    ({"env_name": "default"}, "frozen environment"),
    ({"env_name": "kb"}, "reserved"),
    ({"env_name": "abcd"}, "invalid"),
])
def test_a_frozen_or_unnamed_synthesis_is_refused(context, reason):
    with pytest.raises(ValueError, match=reason):
        naming.require_deployable_context(_Node(**context))


def test_a_domain_mode_context_key_is_not_a_way_around_the_name():
    """There is no shared-domain mode: its context key neither selects anything nor
    excuses a missing environment name."""
    assert naming.require_deployable_context(
        _Node(env_name="v3", memory_domain_mode="shared")) == "v3"
    with pytest.raises(ValueError, match="env_name is empty"):
        naming.require_deployable_context(_Node(memory_domain_mode="dedicated"))


def test_app_calls_the_gate_before_it_constructs_a_stack():
    lines = (INFRA / "app.py").read_text().splitlines()
    code = [(i, line) for i, line in enumerate(lines) if not line.lstrip().startswith("#")]
    gate = next(i for i, line in code if "require_deployable_context(app.node)" in line)
    first_stack = min(i for i, line in code if "Stack(" in line and "import" not in line)
    assert gate < first_stack
    assert "env_name_from_context" not in "\n".join(line for _, line in code)


@pytest.mark.parametrize("context,reason", [
    ({}, "env_name is empty"),
    ({"env_name": ""}, "env_name is empty"),
    ({"env_name": "default"}, "frozen environment"),
])
def test_running_the_app_without_a_named_environment_exits_before_synthesis(
    tmp_path, context, reason,
):
    env = {**os.environ, "CDK_CONTEXT_JSON": json.dumps(context), "CDK_OUTDIR": str(tmp_path)}
    out = subprocess.run(
        [sys.executable, "app.py"], cwd=INFRA, env=env, capture_output=True, text=True,
        timeout=180,
    )
    assert out.returncode != 0
    assert reason in out.stderr
    assert not list(tmp_path.glob("*.template.json"))
