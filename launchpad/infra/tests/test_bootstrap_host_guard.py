"""infra/ec2/bootstrap-host.sh — the first boot refuses the frozen environments.

The guard block is executed as written (extracted between its markers) with a recording
`signal_stack`, so the refusal, its failure signal and its position are all exercised
without a host.
"""

import re
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "ec2" / "bootstrap-host.sh"
START, END = "# >>> environment guard", "# <<< environment guard"


def _text() -> str:
    return SCRIPT.read_text()


def _run_guard(env_name: str) -> subprocess.CompletedProcess:
    text = _text()
    block = text[text.index(START):text.index(END)]
    program = (
        "set -Eeuo pipefail\n"
        'signal_stack() { echo "SIGNAL $1"; }\n'
        f"{block}\n"
        'echo "CONTINUED"\n'
    )
    return subprocess.run(
        ["bash", "-c", program], capture_output=True, text=True,
        env={"PATH": "/usr/bin:/bin", "LAUNCHPAD_BOOT_ENV_NAME": env_name},
    )


@pytest.mark.parametrize("env_name", ["v3", "n1", "lab", "x7"])
def test_a_named_environment_boots(env_name):
    out = _run_guard(env_name)
    assert out.returncode == 0, out.stderr
    assert out.stdout == "CONTINUED\n"


@pytest.mark.parametrize("env_name,reason", [
    ("", "EnvName is empty"),
    ("default", "is a frozen environment"),
    ("kb", "is a reserved environment name"),
    ("V2", "is not an environment name"),
    ("abcd", "is not an environment name"),
    # digits only: it would end the way an unsuffixed name's region does
    ("7", "the first a letter"),
    ("1", "the first a letter"),
])
def test_a_frozen_or_unnamed_environment_is_refused_and_the_stack_is_failed(env_name, reason):
    out = _run_guard(env_name)
    assert out.returncode == 1
    assert "bootstrap refused" in out.stderr and reason in out.stderr
    # the stack is told at once; nothing after the guard runs
    assert out.stdout == "SIGNAL FAILURE\n"


def test_the_guard_runs_before_any_credential_read_or_deploy():
    lines = _text().splitlines()
    code = [(i, line) for i, line in enumerate(lines) if not line.lstrip().startswith("#")]
    guard_end = lines.index(END)
    armed = next(i for i, line in code if line == "trap 'signal_stack FAILURE || true' ERR")
    assert armed < lines.index(START)
    for later in ("aws ssm get-parameter", "require_cdk_toolkit", "make bootstrap",
                  "LAUNCHPAD_CDK_CONTEXT=", "/etc/launchpad/env"):
        first = min(i for i, line in code if later in line)
        assert first > guard_end, later


def test_the_body_has_no_default_environment_and_no_domain_mode_choice():
    text = _text()
    assert ': "${LAUNCHPAD_BOOT_ENV_NAME?}"' in text
    assert "ENV_NAME:=" not in text
    # the domain layout is not a choice anywhere: no bootstrap key, and no backend
    # setting to write (the backend has none)
    assert "MEMORY_DOMAIN_MODE" not in text
    assert "shared" not in re.sub(r"(?m)^\s*#.*$", "", text)
