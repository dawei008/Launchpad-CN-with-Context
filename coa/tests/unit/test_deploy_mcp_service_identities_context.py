# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""``deploy.sh`` forwards ``SCL_MCP_SERVICE_IDENTITIES`` as the ``mcp_service_identities`` CDK context.

The value is a JSON array with quotes, brackets and commas; it must reach ``cdk`` as one
argument, unchanged. Unset, no such context is passed. Same harness as
``test_deploy_graph_sources_context.py``: nothing here reaches AWS or builds anything.

No script reads ``SCL_MCP_SERVICE_ALARM_EMAIL`` (the deployment has no alarm e-mail
notification): set, it changes nothing in either partition (harness of
``test_deploy_partition_switches.py``, which takes a region).
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

# The harness of the sibling test (this directory is not a package).
_spec = importlib.util.spec_from_file_location(
    "_deploy_context_harness", Path(__file__).with_name("test_deploy_graph_sources_context.py")
)
assert _spec is not None and _spec.loader is not None
_harness = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_harness)
_deploy = _harness._deploy

_spec = importlib.util.spec_from_file_location(
    "_deploy_partition_harness", Path(__file__).with_name("test_deploy_partition_switches.py")
)
assert _spec is not None and _spec.loader is not None
_partition_harness = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_partition_harness)
_deploy_in = _partition_harness._deploy
_CHINA, _COMMERCIAL = _partition_harness._CHINA, _partition_harness._COMMERCIAL

_IDENTITIES = json.dumps(
    [
        {
            "name": "launchpad",
            "principal": "6f1c2a4e-0000-4000-8000-00000000abcd",
            "callerRoleArn": "arn:aws-cn:iam::123456789012:role/launchpad-gateway-role-cn-northwest-1",
        }
    ]
)


def _service_context(argv: list[str]) -> list[str]:
    return [argv[i + 1] for i, a in enumerate(argv) if a == "--context" and argv[i + 1].startswith("mcp_service")]


def test_unset_passes_no_service_identity_context(tmp_path: Path) -> None:
    cdk, _ = _deploy(tmp_path)
    assert cdk
    for argv in cdk.values():
        assert _service_context(argv) == []


def test_the_json_reaches_synth_and_deploy_as_one_unchanged_argument(tmp_path: Path) -> None:
    cdk, _ = _deploy(tmp_path, SCL_MCP_SERVICE_IDENTITIES=_IDENTITIES)
    assert {"synth", "deploy"} <= set(cdk)
    for argv in cdk.values():
        (context,) = _service_context(argv)
        key, _, value = context.partition("=")
        assert key == "mcp_service_identities"
        assert json.loads(value) == json.loads(_IDENTITIES)
        assert value == _IDENTITIES


_ALARM_EMAIL = "alarms@example.com"  # a placeholder on a reserved domain


@pytest.mark.parametrize("region", [_CHINA, _COMMERCIAL])
def test_the_removed_alarm_address_variable_is_not_read(tmp_path: Path, region: str) -> None:
    """There is no e-mail notification: a deploy environment that sets the variable deploys
    as one that does not - nothing is refused, nothing is forwarded, and the value is never printed."""
    result, calls = _deploy_in(
        tmp_path / "with", region, SCL_MCP_SERVICE_IDENTITIES=_IDENTITIES, SCL_MCP_SERVICE_ALARM_EMAIL=_ALARM_EMAIL
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert {call.split(" cdk ")[1].split()[0] for call in calls if " cdk " in call} >= {"synth", "deploy"}
    assert "mcp_service_alarm_email" not in output + "\n".join(calls)
    assert _ALARM_EMAIL not in output + "\n".join(calls)
    (printed,) = [line for line in output.splitlines() if line.startswith("CDK context:")]

    without, calls_without = _deploy_in(tmp_path / "without", region, SCL_MCP_SERVICE_IDENTITIES=_IDENTITIES)
    assert without.returncode == 0, without.stdout + without.stderr
    (printed_without,) = [line for line in without.stdout.splitlines() if line.startswith("CDK context:")]
    assert printed == printed_without
    assert f"--context mcp_service_identities={_IDENTITIES}" in printed
    assert len(calls) == len(calls_without)
