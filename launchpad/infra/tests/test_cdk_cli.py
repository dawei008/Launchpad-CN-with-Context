"""infra/ec2/cdk-cli.sh: the pinned AWS CDK CLI and the read-only check of the account's
shared CDK bootstrap stack — sourced by bootstrap-host.sh (first boot) and
scripts/host-update.sh (--with-cdk).

Hermetic: every function runs in bash against fake `cdk` / `npm` / `aws` executables that
log how they were called, so a test proves what would reach the real tools — in particular
that nothing here can bootstrap or upgrade CDKToolkit. The last test synthesizes the CDK app
and ties the two constants about the bootstrap stack to what the app really asks for.
"""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

INFRA = Path(__file__).resolve().parents[1]
LIB = INFRA / "ec2" / "cdk-cli.sh"
TEXT = LIB.read_text(encoding="utf-8")


def _constant(name: str) -> str:
    match = re.search(rf"^{name}=(\S+)$", TEXT, re.M)
    assert match, f"{name} is not defined in {LIB.name}"
    return match.group(1)


PIN = _constant("LAUNCHPAD_CDK_CLI_VERSION")
QUALIFIER = _constant("LAUNCHPAD_CDK_BOOTSTRAP_QUALIFIER")
MIN_VERSION = int(_constant("LAUNCHPAD_CDK_BOOTSTRAP_MIN_VERSION"))
VERSION_PARAMETER = f"/cdk-bootstrap/{QUALIFIER}/version"


class Fakes:
    """A PATH directory of logging fakes. `calls()` is every invocation, in order, as
    `<tool> <args…>` lines."""

    def __init__(self, base: Path):
        self.bin = base / "bin"
        self.bin.mkdir()
        self.log = base / "calls"
        self.log.write_text("")

    def add(self, tool: str, body: str = "exit 0") -> None:
        path = self.bin / tool
        path.write_text(f'#!/bin/bash\necho "{tool} $*" >> "{self.log}"\n{body}\n')
        path.chmod(0o755)

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines()

    def run(self, script: str, *args: str) -> subprocess.CompletedProcess:
        # the fakes first, then only the system directories: the dev box's own cdk / aws /
        # npm (often under ~/.npm-global or /usr/local/bin) must never answer for a missing fake
        env = {"PATH": f"{self.bin}{os.pathsep}/usr/bin{os.pathsep}/bin", "HOME": str(self.bin)}
        return subprocess.run(
            ["bash", "-Eeuo", "pipefail", "-c", f'. "{LIB}"\n{script}', "_", *args],
            env=env, capture_output=True, text=True,
        )


@pytest.fixture
def fakes(tmp_path: Path) -> Fakes:
    return Fakes(tmp_path)


def test_library_parses_and_is_shellcheck_clean():
    subprocess.run(["bash", "-n", str(LIB)], check=True)
    if shutil.which("shellcheck") is None:
        pytest.skip("shellcheck not installed")
    # SC2034: the constants are read by the scripts that source this file
    subprocess.run(["shellcheck", "-S", "warning", "-e", "SC2034", str(LIB)], check=True)


def test_sourcing_changes_no_shell_option_and_runs_nothing(fakes):
    for tool in ("cdk", "npm", "aws"):
        fakes.add(tool)
    out = fakes.run('before="$(set +o)"; . "$1"; [ "$before" = "$(set +o)" ] && echo same',
                    str(LIB))
    assert out.returncode == 0 and out.stdout.strip() == "same", out.stderr
    assert fakes.calls() == []


# ── the pin ───────────────────────────────────────────────────────────────────────────────


def test_the_cli_version_is_one_exact_release():
    assert re.fullmatch(r"2\.\d+\.\d+", PIN), PIN   # never a range, a tag or "latest"
    assert TEXT.count("LAUNCHPAD_CDK_CLI_VERSION=") == 1


def test_the_two_host_scripts_take_the_cli_from_this_file_only():
    # the pin is in ONE place: neither script installs a CDK CLI by itself or names a version
    for script in (INFRA / "ec2" / "bootstrap-host.sh",
                   INFRA.parent / "scripts" / "host-update.sh"):
        text = script.read_text(encoding="utf-8")
        code = "\n".join(line.split("#", 1)[0] for line in text.splitlines())
        assert "cdk-cli.sh" in code, script.name
        assert "install_cdk_cli" in code and "require_cdk_cli" in code, script.name
        assert "require_cdk_toolkit" in code, script.name
        assert not re.search(r"npm install[^\n]*aws-cdk", code), script.name
        assert PIN not in code, f"{script.name} repeats the pinned version"


def test_install_is_a_global_npm_install_of_exactly_the_pin(fakes):
    fakes.add("npm")
    out = fakes.run("install_cdk_cli")
    assert out.returncode == 0, out.stderr
    # root's own cache, named explicitly: host-update.sh points npm at the checkout owner's
    # cache, and a root-run install must not leave root-owned entries there
    assert fakes.calls() == [
        f"npm install --global --no-audit --no-fund --cache /root/.npm aws-cdk@{PIN}"
    ]


def test_install_goes_through_the_callers_run_hook(fakes):
    fakes.add("npm")
    out = fakes.run('plan() { printf "+ %s\\n" "$*"; }; install_cdk_cli plan')
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == (
        f"+ npm install --global --no-audit --no-fund --cache /root/.npm aws-cdk@{PIN}")
    assert fakes.calls() == []   # a dry run installs nothing


def test_a_failed_install_fails_the_caller(fakes):
    fakes.add("npm", "exit 1")
    assert fakes.run("install_cdk_cli; echo reached").returncode != 0


@pytest.mark.parametrize(("banner", "expected"), [
    (f"{PIN} (build 425ccb0)", PIN),
    ("2.1145.0 (build 13877dc)", "2.1145.0"),
    ("2.1145.0", "2.1145.0"),
])
def test_cli_version_is_the_first_word_cdk_prints(fakes, banner, expected):
    fakes.add("cdk", f'echo "{banner}"; echo "a notice on a second line"')
    out = fakes.run("cdk_cli_version")
    assert out.returncode == 0 and out.stdout == expected
    assert fakes.calls() == ["cdk --version"]


def test_require_cli_accepts_the_pin_only(fakes):
    fakes.add("cdk", f'echo "{PIN} (build x)"')
    out = fakes.run("require_cdk_cli")
    assert out.returncode == 0, out.stderr
    assert f"cdk cli: {PIN}" in out.stdout

    fakes.add("cdk", 'echo "2.9999.0 (build x)"')
    out = fakes.run("require_cdk_cli && echo accepted")
    assert out.returncode == 1 and "accepted" not in out.stdout
    assert f"cdk cli: 2.9999.0, but infra/ec2/cdk-cli.sh pins {PIN}" in out.stderr


def test_require_cli_reports_a_host_without_cdk(fakes):
    out = fakes.run("require_cdk_cli && echo accepted")   # no cdk on PATH at all
    assert out.returncode == 1 and "accepted" not in out.stdout
    assert f"cdk cli: not installed, but infra/ec2/cdk-cli.sh pins {PIN}" in out.stderr


# ── the bootstrap stack: read, never written ──────────────────────────────────────────────


def test_toolkit_check_is_one_read_of_the_version_parameter(fakes):
    fakes.add("aws", "echo 33")
    out = fakes.run("require_cdk_toolkit cn-northwest-1")
    assert out.returncode == 0, out.stderr
    assert fakes.calls() == [
        f"aws ssm get-parameter --name {VERSION_PARAMETER} --region cn-northwest-1 "
        "--query Parameter.Value --output text"
    ]
    assert f"cdk bootstrap stack: version 33 (>= {MIN_VERSION} needed)" in out.stdout
    assert "never bootstraps or upgrades it" in out.stdout


def test_toolkit_check_without_a_region_uses_the_cli_default(fakes):
    fakes.add("aws", f"echo {MIN_VERSION}")
    out = fakes.run("require_cdk_toolkit")
    assert out.returncode == 0, out.stderr
    assert fakes.calls() == [
        f"aws ssm get-parameter --name {VERSION_PARAMETER} --query Parameter.Value --output text"
    ]


def _refused(fakes: Fakes, aws_body: str) -> subprocess.CompletedProcess:
    fakes.add("aws", aws_body)
    fakes.add("cdk")
    fakes.add("npm")
    out = fakes.run("require_cdk_toolkit cn-northwest-1 && echo accepted")
    assert out.returncode == 1 and "accepted" not in out.stdout
    # whatever the reason, the answer is instructions — never an attempt to bootstrap:
    # the only call made is the one read
    assert [c.split()[0:3] for c in fakes.calls()] == [["aws", "ssm", "get-parameter"]]
    assert "A Launchpad host never runs `cdk bootstrap`" in out.stderr
    assert "operator's machine" in out.stderr and "record that it was done" in out.stderr
    return out


def test_a_region_that_was_never_bootstrapped_is_refused_with_instructions(fakes):
    out = _refused(fakes, 'echo "An error occurred (ParameterNotFound) when calling the '
                          'GetParameter operation: " >&2; exit 254')
    assert (f"cdk bootstrap stack: NOT FOUND — {VERSION_PARAMETER} does not exist "
            "in cn-northwest-1") in out.stderr


def test_a_bootstrap_stack_that_is_too_old_is_refused(fakes):
    out = _refused(fakes, f"echo {MIN_VERSION - 1}")
    assert (f"cdk bootstrap stack: version {MIN_VERSION - 1}, but the Launchpad stacks need "
            f"{MIN_VERSION} or newer") in out.stderr


def test_an_unreadable_version_is_refused_and_the_error_is_shown(fakes):
    out = _refused(fakes, 'echo "An error occurred (AccessDeniedException) when calling the '
                          'GetParameter operation: not authorized" >&2; exit 254')
    assert "could not read" in out.stderr and "AccessDeniedException" in out.stderr
    assert "NOT FOUND" not in out.stderr


@pytest.mark.parametrize("value", ["None", "", "v33", "3 3"])
def test_a_value_that_is_not_a_version_number_is_refused(fakes, value):
    out = _refused(fakes, f'echo "{value}"')
    assert "not a version number" in out.stderr


def test_nothing_in_the_library_can_run_cdk_bootstrap():
    # the phrase appears in prose only — comments, messages, the operator instructions.
    # As a COMMAND, `cdk` is only ever asked for its version, and nothing here talks to
    # CloudFormation or writes a parameter.
    in_heredoc = False
    for n, line in enumerate(TEXT.splitlines(), 1):
        if line.strip() == "cat <<'EOF'":
            in_heredoc = True
            continue
        if line.strip() == "EOF":
            in_heredoc = False
            continue
        code = "" if in_heredoc else line.split("#", 1)[0]
        command = re.search(r'(?:^|[;&|({]|\bthen\b|"\$run")\s*cdk\s+(\S+)', code)
        if command:
            assert command.group(1) == "--version", f"{n}: {line.strip()}"
        assert not re.search(r"\b(cloudformation|put-parameter|delete-parameter)\b", code), (
            f"{n}: {line.strip()}")
    assert "cdk --version" in TEXT


# ── the constants match what the CDK app asks for ─────────────────────────────────────────


@pytest.fixture(scope="module")
def cloud_assembly(tmp_path_factory) -> dict:
    """`infra/app.py` synthesized the way a host's `cdk deploy` runs it (a named
    environment), with no AWS call: account and region are given."""
    out_dir = tmp_path_factory.mktemp("cdk.out")
    env = {
        **os.environ, "CDK_OUTDIR": str(out_dir), "CDK_DEFAULT_ACCOUNT": "111111111111",
        "CDK_DEFAULT_REGION": "cn-northwest-1",
        "CDK_CONTEXT_JSON": json.dumps({"env_name": "v3"}),
        "AWS_EC2_METADATA_DISABLED": "true",
    }
    subprocess.run([sys.executable, "app.py"], cwd=INFRA, env=env, check=True,
                   capture_output=True, text=True)
    return json.loads((out_dir / "manifest.json").read_text())


def test_the_bootstrap_floor_and_qualifier_are_what_the_stacks_require(cloud_assembly):
    requirements = {
        name: artifact["properties"]
        for name, artifact in cloud_assembly["artifacts"].items()
        if "requiresBootstrapStackVersion" in artifact.get("properties", {})
    }
    stacks = [n for n, a in cloud_assembly["artifacts"].items()
              if a["type"] == "aws:cloudformation:stack"]
    assert len(stacks) == 3 and set(stacks) <= set(requirements), stacks
    for name, properties in requirements.items():
        # a stack or asset manifest that starts needing a newer bootstrap stack must raise
        # the floor here — otherwise the host's check passes and `cdk deploy` fails later
        assert properties["requiresBootstrapStackVersion"] <= MIN_VERSION, name
        # ...and the parameter the host reads is the one CloudFormation resolves for them
        assert properties["bootstrapStackVersionSsmParameter"] == VERSION_PARAMETER, name
    assert max(p["requiresBootstrapStackVersion"] for p in requirements.values()) == MIN_VERSION
