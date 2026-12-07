# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""``deploy.sh`` refuses to create stacks over what an earlier deployment of the same name kept.

A deployment keeps its data when it is destroyed (``data_retention=retain``); ``destroy.sh``
records what it kept on the host it runs on. A later deploy from that host reads the record
(``scripts/lib/kept_resources.py blocking``, no AWS call) before it builds or deploys anything.
The record's own behaviour is tested in ``test_retained_resources.py``.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest
from deploy_fixtures import PREFIX

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_LEDGER_TOOL = _ROOT / "scripts" / "lib" / "kept_resources.py"


def _load(name: str):  # type: ignore[no-untyped-def]
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(f"{name}.py"))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_harness = _load("test_deploy_partition_switches")
_REGION = _harness._CHINA


def _record(tmp_path: Path, *rows: tuple[str, str, str, str]) -> Path:
    """This host's record for the deployment the harness deploys (HOME is the test's directory)."""
    ledger = tmp_path / ".local" / "state" / "coa-retained" / f"{PREFIX}-dev.{_REGION}.tsv"
    ledger.parent.mkdir(parents=True)
    lines = ["stack\ttype\tlogical_id\tphysical_id\tpolicy\tkept"]
    lines += [
        f"{stack}\t{rtype}\tLogical{i}\t{name}\tRetainExceptOnCreate\t{kept}"
        for i, (stack, rtype, name, kept) in enumerate(rows)
    ]
    ledger.write_text("\n".join(lines) + "\n")
    return ledger


_KEPT = (
    (f"{PREFIX}-dev-storage", "AWS::Neptune::DBCluster", f"{PREFIX}-dev-neptune", "yes"),
    (f"{PREFIX}-dev-authnz", "AWS::DynamoDB::Table", f"{PREFIX}-dev-roles", "yes"),
)


def test_a_host_without_a_record_deploys(tmp_path: Path) -> None:
    result, calls = _harness._deploy(tmp_path, _REGION)
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"Checking this host's record of resources an earlier {PREFIX}-dev kept..." in result.stdout
    assert any(" cdk deploy " in f" {call} " for call in calls)


def test_a_redeployment_over_kept_resources_is_refused_before_anything_is_built_or_deployed(tmp_path: Path) -> None:
    ledger = _record(tmp_path, *_KEPT)

    result, calls = _harness._deploy(tmp_path, _REGION)

    assert result.returncode == 1, result.stdout + result.stderr
    err = result.stderr
    assert f"ERROR: 2 resource(s) an earlier {PREFIX}-dev kept when it was destroyed are" in err
    assert str(ledger) in err
    assert f"{PREFIX}-dev-neptune" in err and f"{PREFIX}-dev-roles" in err
    assert "1. Keep the data: import the resources into the new stacks" in err
    assert "2. Discard the data: delete each resource for good." in err
    assert "3. Leave them as they are and deploy under another environment name." in err
    assert "forget --prefix" in err
    assert "ERROR: Refusing to deploy: the stack(s) above would be created over the resources listed." in err
    # After the synth and its checks, before any asset is published or any stack touched.
    assert any(" cdk synth " in f" {call} " for call in calls)
    assert not [call for call in calls if " cdk deploy " in f" {call} " or "publish-assets" in call]


def test_resources_recorded_for_a_stack_that_still_exists_do_not_stop_the_deploy(tmp_path: Path) -> None:
    """A teardown that stopped before it deleted the stack: its resources are still the stack's."""
    _record(tmp_path, (f"{PREFIX}-dev-storage", "AWS::Neptune::DBCluster", f"{PREFIX}-dev-neptune", ""))
    result, calls = _harness._deploy(tmp_path, _REGION)
    assert result.returncode == 0, result.stdout + result.stderr
    assert any(" cdk deploy " in f" {call} " for call in calls)


def test_after_forget_the_deploy_goes_on(tmp_path: Path) -> None:
    _record(tmp_path, *_KEPT)
    forgot = subprocess.run(
        [sys.executable, str(_LEDGER_TOOL), "forget", "--prefix", PREFIX, "--env", "dev", "--region", _REGION],
        env={**os.environ, "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert forgot.returncode == 0, forgot.stderr
    assert f"Forgot 2 recorded resource(s) of {PREFIX}-dev" in forgot.stdout

    result, calls = _harness._deploy(tmp_path, _REGION)

    assert result.returncode == 0, result.stdout + result.stderr
    assert any(" cdk deploy " in f" {call} " for call in calls)


def test_the_check_adds_no_aws_call_to_the_deploy(tmp_path: Path) -> None:
    """The build host's role is the minimum the deploy path calls (dev-setup.md section 6.5)."""
    _record(tmp_path, *_KEPT)
    source = _LEDGER_TOOL.read_text()
    assert "subprocess" not in source and "boto3" not in source
