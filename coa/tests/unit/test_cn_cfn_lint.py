# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""scripts/cn-cfn-lint.sh: errors fail, warnings are listed, a tool that did not run is not a pass.

The script runs a pinned cfn-lint through ``uvx`` on the templates of a synth output.
Here ``uvx`` is a stand-in that prints prepared findings, so the tests cover what the
script does with them. Nothing is downloaded and nothing is synthesized.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "cn-cfn-lint.sh"


def _run(tmp_path: Path, findings: str, exit_code: int, *, templates: int = 2) -> subprocess.CompletedProcess[str]:
    out = tmp_path / "cdk.out"
    out.mkdir()
    for index in range(templates):
        (out / f"coa-dev-stack{index}.template.json").write_text('{"Resources": {}}')
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    uvx = bin_dir / "uvx"
    uvx.write_text(
        "#!/bin/bash\n"
        f'printf \'%s\\n\' "$*" > "{tmp_path}/uvx.args"\n'
        f"cat <<'FINDINGS'\n{findings}\nFINDINGS\n"
        f"exit {exit_code}\n"
    )
    uvx.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    return subprocess.run(
        ["bash", str(_SCRIPT), "-d", str(out), "cn-northwest-1"], env=env, capture_output=True, text=True, check=False
    )


def test_no_finding_passes_and_names_the_region_and_the_pinned_version(tmp_path: Path) -> None:
    result = _run(tmp_path, "", 0)

    assert result.returncode == 0, result.stderr
    assert "OK — 0 errors, 0 warning(s) in 2 templates for cn-northwest-1" in result.stdout
    args = (tmp_path / "uvx.args").read_text()
    assert args.startswith("cfn-lint==")
    assert "--regions cn-northwest-1" in args
    assert args.count(".template.json") == 2


def test_an_error_fails_and_is_printed(tmp_path: Path) -> None:
    finding = (
        "/x/coa-dev-stack0.template.json:1:10:1:20:E3006:"
        "Resource type 'AWS::Cognito::UserPool' does not exist in 'cn-northwest-1'"
    )
    result = _run(tmp_path, finding, 2)

    assert result.returncode == 1
    assert "1 error(s)" in result.stderr
    assert "E3006:Resource type 'AWS::Cognito::UserPool' does not exist" in result.stderr


def test_warnings_alone_pass_and_are_counted_by_rule(tmp_path: Path) -> None:
    findings = "\n".join(
        [
            "/x/coa-dev-stack0.template.json:1:1:1:2:W3005:redundant DependsOn",
            "/x/coa-dev-stack1.template.json:1:1:1:2:W3005:redundant DependsOn",
            "/x/coa-dev-stack1.template.json:1:5:1:9:W3045:legacy property",
        ]
    )
    result = _run(tmp_path, findings, 4)

    assert result.returncode == 0, result.stderr
    assert "3 warning(s), by rule" in result.stdout
    assert "2 :W3005:" in result.stdout and "1 :W3045:" in result.stdout
    assert "OK — 0 errors, 3 warning(s)" in result.stdout


def test_a_tool_that_did_not_run_is_a_failure(tmp_path: Path) -> None:
    result = _run(tmp_path, "error: Failed to fetch package", 1)

    assert result.returncode == 1
    assert "cfn-lint did not run" in result.stderr


def test_a_directory_without_templates_and_a_missing_region_are_usage_errors(tmp_path: Path) -> None:
    assert _run(tmp_path, "", 0, templates=0).returncode == 2
    result = subprocess.run(["bash", str(_SCRIPT)], capture_output=True, text=True, check=False)
    assert result.returncode == 2


@pytest.mark.parametrize("code", [127, 126, 2, 4, 6, 1])
def test_a_non_zero_exit_without_any_finding_is_never_reported_as_ok(tmp_path: Path, code: int) -> None:
    """127 (no uvx) and 2/4/6 without output do not print OK - 0 errors."""
    result = _run(tmp_path, "uvx: command not found", code)

    assert result.returncode == 1
    assert "did not run" in result.stderr
    assert "OK" not in result.stdout


def test_an_exit_outside_cfn_lints_range_fails_even_with_finding_lines(tmp_path: Path) -> None:
    result = _run(tmp_path, "/x/a.template.json:1:1:1:2:W3005:something", 127)

    assert result.returncode == 1
    assert "did not run" in result.stderr
