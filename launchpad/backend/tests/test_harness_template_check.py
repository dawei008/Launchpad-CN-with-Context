"""The self-check script passes on the fixture template and fails loudly otherwise."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests import conftest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "harness_template_check.py"
FIXTURE = ROOT / "backend" / "tests" / "fixtures" / "harness_runtime_min"
ENV_NAME_VAR = "LAUNCHPAD_ENV_NAME"


def _run(*args: str, env_name: str | None = None) -> subprocess.CompletedProcess[str]:
    """Run the script the way the gate does: a fresh process, and by default NO environment
    name in its environment (``env_name`` sets one)."""
    env = {k: v for k, v in os.environ.items() if k != ENV_NAME_VAR}
    if env_name is not None:
        env[ENV_NAME_VAR] = env_name
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args], cwd=ROOT / "backend", capture_output=True,
        text=True, env=env,
    )


def test_script_passes_on_the_fixture_template():
    proc = _run("--template", str(FIXTURE))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "harness_template_check: OK" in proc.stdout
    assert "7 files" in proc.stdout and "anchors A1–A12" in proc.stdout


@pytest.mark.parametrize("env_name", [None, "", "v3"])
def test_script_does_not_depend_on_the_callers_environment_name(env_name):
    """Model credential names carry the environment name and an empty one is refused, so
    the script names its own check-only environment: it passes with no name, an empty name
    or a host's real name in the caller's environment."""
    proc = _run("--template", str(FIXTURE), env_name=env_name)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "harness_template_check: OK" in proc.stdout
    assert "EnvNameRequiredError" not in proc.stdout + proc.stderr


def test_the_check_environment_is_the_suites_model_credential_environment():
    """One throwaway name for both hermetic paths (`tests/conftest.py`)."""
    source = SCRIPT.read_text(encoding="utf-8")
    assert f'CHECK_ENV_NAME = "{conftest.MODEL_CREDENTIAL_TEST_ENV}"' in source


def test_script_fails_on_a_missing_template(tmp_path):
    proc = _run("--template", str(tmp_path / "absent"))
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "harness_template_check: FAIL (1 problem(s))" in proc.stdout
    assert "harness-template.md" in proc.stdout


def test_the_help_says_what_the_check_covers():
    result = _run("--help")
    assert result.returncode == 0
    said = " ".join(result.stdout.split())
    assert ("Anchor, redaction and render self-check for the vendored Harness template. "
            "Run from backend/:") in said
