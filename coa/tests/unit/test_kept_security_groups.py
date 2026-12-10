# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The security groups destroy.sh keeps out of a stack's delete, in this host's record.

``keep`` writes them after the stack is gone, ``security-groups`` reads them back for every
later run's sweep. A security group holds no data: it never refuses a redeployment.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_TOOL = Path(__file__).resolve().parents[2] / "scripts" / "lib" / "kept_resources.py"
_DEPLOYMENT = ["--prefix", "coa3", "--env", "v3", "--region", "cn-northwest-1"]


def _run(tmp_path: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "SCL_RETAINED_RECORD_DIR": str(tmp_path)}
    return subprocess.run(
        [sys.executable, str(_TOOL), *arguments], env=env, capture_output=True, text=True, timeout=60, check=False
    )


def test_a_kept_group_is_recorded_once_and_read_back(tmp_path: Path) -> None:
    for _ in range(2):  # a later run that keeps it again adds nothing
        keep = ("keep", *_DEPLOYMENT, "--stack", "coa3-v3-identity", "--group", "JwksClientSGF05C680C=sg-0aa")
        assert _run(tmp_path, *keep).returncode == 0
    other = ("keep", *_DEPLOYMENT, "--stack", "coa3-v3-mcp", "--group=McpSGB45EC69C=sg-0bb")
    assert _run(tmp_path, *other).returncode == 0

    ledger = (tmp_path / "coa3-v3.cn-northwest-1.tsv").read_text()
    assert ledger.count("sg-0aa") == 1
    assert "coa3-v3-identity\tAWS::EC2::SecurityGroup\tJwksClientSGF05C680C\tsg-0aa\tdestroy.sh\tyes" in ledger
    assert _run(tmp_path, "security-groups", *_DEPLOYMENT).stdout.split() == ["sg-0aa", "sg-0bb"]


def test_what_is_not_a_group_id_is_not_recorded(tmp_path: Path) -> None:
    keep = ("keep", *_DEPLOYMENT, "--stack", "coa3-v3-identity", "--group", "Odd=vpc-1", "--group", "=sg-1")
    assert _run(tmp_path, *keep).returncode == 0
    assert _run(tmp_path, "security-groups", *_DEPLOYMENT).stdout == ""


def test_a_kept_group_does_not_refuse_a_redeployment(tmp_path: Path) -> None:
    keep = ("keep", *_DEPLOYMENT, "--stack", "coa3-v3-identity", "--group", "JwksClientSGF05C680C=sg-0aa")
    assert _run(tmp_path, *keep).returncode == 0
    assert _run(tmp_path, "blocking", *_DEPLOYMENT).returncode == 0
