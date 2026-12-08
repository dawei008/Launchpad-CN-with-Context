"""scripts/mirror_base_images.sh and scripts/install_policy_host.sh — no default target.

The mirror script runs for real against fake `aws` / `docker` commands that record every
invocation; the installer's guard block (it needs root and a host) is executed as written,
extracted between its markers. Hermetic.
    cd backend && uv run pytest ../scripts/tests/test_host_script_guards.py -q
"""

from __future__ import annotations

import stat
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
MIRROR = SCRIPTS / "mirror_base_images.sh"
INSTALL = SCRIPTS / "install_policy_host.sh"
START, END = "# >>> environment guard", "# <<< environment guard"

FAKE = """#!/usr/bin/env bash
printf '%s %s\\n' "$(basename "$0")" "$*" >> "$CALL_LOG"
case "$*" in
  *get-caller-identity*Account*) echo "123456789012" ;;
  *get-caller-identity*Arn*) echo "arn:aws-cn:sts::123456789012:assumed-role/x/y" ;;
  *get-login-password*) echo "token" ;;
  # `docker login --password-stdin` reads the token: a fake that exits without reading it
  # races the writer, which then dies of SIGPIPE and fails the script under `pipefail`
  *login*--password-stdin*) cat >/dev/null ;;
esac
"""


@pytest.fixture
def mirror(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("aws", "docker"):
        fake = bin_dir / name
        fake.write_text(FAKE)
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    log = tmp_path / "calls.log"
    log.write_text("")

    def _run(**env: str) -> tuple[subprocess.CompletedProcess, list[str]]:
        run_env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "CALL_LOG": str(log),
                   "AWS_REGION": "cn-northwest-1"}
        run_env.update(env)
        out = subprocess.run(["bash", str(MIRROR)], capture_output=True, text=True, env=run_env)
        return out, log.read_text().splitlines()

    return _run


def test_the_mirror_has_no_default_prefix(mirror):
    """No prefix is assumed: `base` is where the builds of an environment whose names
    carry no suffix pull from."""
    out, calls = mirror()
    assert out.returncode == 2
    assert "BASE_IMAGE_MIRROR_PREFIX is required" in out.stderr
    assert calls == []


@pytest.mark.parametrize("prefix,reason", [
    ("base", "is reserved: ECR repositories are account-wide"),
    ("Base/x y", "is not an ECR repository prefix"),
    ("-base", "is not an ECR repository prefix"),
])
def test_the_mirror_refuses_the_frozen_prefix_before_any_call(mirror, prefix, reason):
    out, calls = mirror(BASE_IMAGE_MIRROR_PREFIX=prefix)
    assert out.returncode == 2
    assert reason in out.stderr
    assert calls == []


def test_the_mirror_pushes_only_under_the_named_prefix(mirror):
    out, calls = mirror(BASE_IMAGE_MIRROR_PREFIX="base-x1")
    assert out.returncode == 0, out.stderr
    pushes = [call for call in calls if call.startswith("docker push")]
    assert pushes == [
        "docker push 123456789012.dkr.ecr.cn-northwest-1.amazonaws.com.cn/base-x1/python:3.13-slim"
    ]
    repos = [call for call in calls if "repository" in call]
    assert repos and all("base-x1/python" in call for call in repos)
    assert not any("/base/python" in call or " base/python" in call for call in calls)


def _run_install_guard(tmp_path, env_file_text: str | None) -> subprocess.CompletedProcess:
    text = INSTALL.read_text()
    block = text[text.index(START):text.index(END)]
    env_file = tmp_path / "env"
    if env_file_text is not None:
        env_file.write_text(env_file_text)
    return subprocess.run(
        ["bash", "-c", f"set -Eeuo pipefail\n{block}\necho CONTINUED\n"],
        capture_output=True, text=True,
        env={"PATH": "/usr/bin:/bin", "LAUNCHPAD_ENV_FILE": str(env_file)},
    )


def test_the_installer_continues_on_a_named_host(tmp_path):
    out = _run_install_guard(tmp_path, "LAUNCHPAD_REGION=cn-northwest-1\nLAUNCHPAD_ENV_NAME=v3\n")
    assert out.returncode == 0, out.stderr
    assert out.stdout == "CONTINUED\n"


@pytest.mark.parametrize("env_file_text,reason", [
    (None, "LAUNCHPAD_ENV_NAME is empty"),                      # no env file at all
    ("LAUNCHPAD_REGION=cn-northwest-1\n", "LAUNCHPAD_ENV_NAME is empty"),
    ("LAUNCHPAD_ENV_NAME=\n", "LAUNCHPAD_ENV_NAME is empty"),
    ("LAUNCHPAD_ENV_NAME=default\n", "frozen or reserved environment"),
    ("LAUNCHPAD_ENV_NAME=kb\n", "frozen or reserved environment"),
    ("LAUNCHPAD_ENV_NAME=V3\n", "is not an environment name"),
    ("LAUNCHPAD_ENV_NAME=v3\nLAUNCHPAD_ENV_NAME=\n", "LAUNCHPAD_ENV_NAME is empty"),  # last wins
])
def test_the_installer_refuses_a_host_without_a_named_environment(
    tmp_path, env_file_text, reason,
):
    out = _run_install_guard(tmp_path, env_file_text)
    assert out.returncode == 2
    assert "install refused" in out.stderr and reason in out.stderr
    assert out.stdout == ""


def test_the_installer_guard_runs_before_the_download_and_the_bootstrap():
    lines = INSTALL.read_text().splitlines()
    code = [(i, line) for i, line in enumerate(lines) if not line.lstrip().startswith("#")]
    guard_end = lines.index(END)
    for later in ("aws s3 cp", "bootstrap.py", "systemctl restart", "sed -i"):
        assert min(i for i, line in code if later in line) > guard_end, later


# ── the engine a first install leaves is the one the release is written for ──────────────
#    (the first-install path must not install whatever artifact it is given — an earlier
#    release's, say — after publishing this release's interceptor)

ENGINE_START, ENGINE_END = "# >>> engine check", "# <<< engine check"


def _run_engine_check(tmp_path, written_for: str | None,
                      engine_says: str) -> subprocess.CompletedProcess:
    text = INSTALL.read_text()
    block = text[text.index(ENGINE_START):text.index(ENGINE_END)]
    repo = tmp_path / "launchpad"
    cargo = repo / "policy-engine" / "crates" / "lp-policy-engine" / "Cargo.toml"
    cargo.parent.mkdir(parents=True)
    if written_for is not None:
        cargo.write_text(f'[package]\nname = "lp-policy-engine"\nversion = "{written_for}"\n')
    engine = tmp_path / "launchpad-policy-engine"
    engine.write_text(f"#!/bin/bash\n{engine_says}\n")
    engine.chmod(engine.stat().st_mode | stat.S_IXUSR)
    return subprocess.run(
        ["bash", "-c", f"set -Eeuo pipefail\nREPO={repo}\nENGINE_BIN={engine}\n{block}\n"
                       "echo CONTINUED\n"],
        capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"},
    )


def test_the_installer_continues_on_the_engine_of_its_release(tmp_path):
    out = _run_engine_check(tmp_path, "0.2.0",
                            """echo '{"engine":"0.2.0","dogwood_language":"1.1.0"}'""")
    assert out.returncode == 0, out.stderr
    assert out.stdout == "CONTINUED\n"


@pytest.mark.parametrize("written_for, engine_says, said", [
    ("0.2.0", """echo '{"engine":"0.1.0"}'""",
     "reports 0.1.0; this release is written for 0.2.0"),
    ("0.2.0", """echo '{"engine":"0.2.0-rc1"}'""", "reports 0.2.0-rc1"),
    ("0.2.0", "exit 1", "reports no version"),
    ("0.2.0", "echo not-json", "reports no version"),
    (None, """echo '{"engine":"0.2.0"}'""", "a version that cannot be read"),
])
def test_the_installer_stops_on_another_engine(tmp_path, written_for, engine_says, said):
    out = _run_engine_check(tmp_path, written_for, engine_says)
    assert out.returncode == 1, out.stdout
    assert said in out.stderr and "CONTINUED" not in out.stdout


def test_the_engine_check_follows_the_install_and_precedes_the_restart():
    text = INSTALL.read_text()
    install = text.index('bash "$REPO/policy-engine/packaging/install.sh"')
    assert install < text.index(ENGINE_START) < text.index("systemctl restart launchpad-backend")
    # the binary the check asks is the one the installer wrote
    assert "ENGINE_BIN=/opt/launchpad-policy-engine/bin/launchpad-policy-engine\n" in text
