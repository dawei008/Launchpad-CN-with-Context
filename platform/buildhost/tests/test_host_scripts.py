"""The scripts that run on the build host (`platform/buildhost/host/`): pins that agree with
the places they must agree with, and what the scripts refuse. Nothing is installed and no
AWS call is made: the tools the scripts call are stand-ins on PATH.

fetch-bundle.sh is exercised end to end, together with `buildhost.py send-bundle`, in
test_buildhost_tool.py.
"""

import hashlib
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import urllib.parse
import zipfile
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]
REPO = HERE.parents[1]
HOST = HERE / "host"
SCRIPTS = sorted(HOST.glob("*.sh"))
REGION = "cn-northwest-1"
BUCKET = f"lpcoa-v3-artifacts-123456789012-{REGION}"


def pins() -> dict[str, str]:
    values = {}
    for line in (HOST / "toolchain.env").read_text().splitlines():
        if line and not line.startswith("#"):
            key, value = line.split("=", 1)
            values[key] = value.strip('"')
    return values


def version(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split("."))


# ---- the scripts as files -----------------------------------------------------------------


def test_the_host_scripts_are_the_expected_ones_and_executable():
    assert [script.name for script in SCRIPTS] == ["fetch-build-inputs.sh", "fetch-bundle.sh", "install-toolchain.sh"]
    for script in SCRIPTS:
        assert os.access(script, os.X_OK), script.name
        assert script.read_text().startswith("#!/usr/bin/env bash\n"), script.name
        assert "set -euo pipefail" in script.read_text(), script.name


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda script: script.name)
def test_bash_parses_it(script):
    done = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck is not installed here")
def test_shellcheck_is_clean():
    done = subprocess.run(["shellcheck", "-x", *map(str, SCRIPTS)], capture_output=True, text=True)
    assert done.returncode == 0, done.stdout


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda script: script.name)
def test_no_script_has_a_default_environment_or_reaches_a_frozen_one(script):
    code = "\n".join(line for line in script.read_text().splitlines() if not line.lstrip().startswith("#"))
    for word in ("lpcoa-v3", "coa3", "coa-dev", "/coa/", "launchpad-"):
        assert word not in code, word
    assert not re.search(r"\b\d{12}\b", code)
    # which bucket and region: only from the file the stack wrote at first boot, never a fallback
    assert not re.search(r"LPCOA_(ARTIFACT_BUCKET|REGION|ENV|COA_PREFIX):-[^}]", code)
    # each step is checked by itself: no `a && b && c`, which goes on after a failure in the middle
    assert not re.search(r"&&[^\n|]*&&", code), "a chain of three"


def test_only_the_environments_own_bucket_is_read_and_nothing_is_written_to_aws():
    for script in SCRIPTS:
        code = "\n".join(line for line in script.read_text().splitlines() if not line.lstrip().startswith("#"))
        calls = re.findall(r"\baws\s+([a-z0-9-]+)\s+([a-z0-9-]+)\b", code)
        if script.name == "install-toolchain.sh":
            assert calls == [], "the toolchain script makes no AWS call"
            continue
        assert calls and set(calls) == {("s3", "cp")}, script.name
        for source in re.findall(r'"(s3://[^"]+)"', code):
            assert source.startswith("s3://${LPCOA_ARTIFACT_BUCKET}/"), source
        assert "aws s3 sync" not in code, "sync fetches nothing and says nothing without s3:ListBucket"


def test_the_toolchain_script_never_bootstraps_cdk():
    code = "\n".join(
        line for line in (HOST / "install-toolchain.sh").read_text().splitlines() if not line.lstrip().startswith("#")
    )
    assert "bootstrap" not in code
    assert "mise" not in code and "github.com" not in code and "docker.io" not in code


# ---- pins ---------------------------------------------------------------------------------


def test_node_and_pnpm_are_the_versions_coa_pins():
    mise = (REPO / "coa" / ".mise.toml").read_text()
    assert pins()["NODE_VERSION"] == re.search(r'^node = "([^"]+)"', mise, re.M)[1]
    assert pins()["PNPM_VERSION"] == re.search(r'^pnpm = "([^"]+)"', mise, re.M)[1]


def test_uv_is_pinned_at_or_above_what_coa_requires():
    required = re.search(r'^required-version = ">=([0-9.]+)"', (REPO / "coa" / "pyproject.toml").read_text(), re.M)[1]
    assert re.fullmatch(r"\d+\.\d+\.\d+", pins()["UV_VERSION"])
    assert version(pins()["UV_VERSION"]) >= version(required)


def test_the_cdk_cli_is_the_one_coa_resolves():
    resolved = set(re.findall(r"^  aws-cdk@([0-9.]+):", (REPO / "coa" / "pnpm-lock.yaml").read_text(), re.M))
    assert resolved == {pins()["CDK_CLI_VERSION"]}


def test_the_cdk_cli_is_the_one_launchpad_hosts_pin():
    pin_file = REPO / "launchpad" / "infra" / "ec2" / "cdk-cli.sh"
    launchpad = re.search(r"^LAUNCHPAD_CDK_CLI_VERSION=([0-9.]+)$", pin_file.read_text(), re.M)[1]
    assert pins()["CDK_CLI_VERSION"] == launchpad


def test_every_pin_is_exact_and_mirrors_are_https():
    values = pins()
    for name in ("NODE_VERSION", "PNPM_VERSION", "UV_VERSION", "CDK_CLI_VERSION"):
        assert re.fullmatch(r"\d+\.\d+\.\d+", values[name]), name
    for name in ("NODE_MIRROR", "NPM_REGISTRY", "PYPI_MIRROR"):
        assert values[name].startswith("https://"), name
    assert re.fullmatch(r"[0-9a-f]{64}", values["NODE_SHA256"]), "without it Node cannot be installed"
    install = (HOST / "install-toolchain.sh").read_text()
    for package, pin in (("uv==", "UV_VERSION"), ("pnpm@", "PNPM_VERSION"), ("aws-cdk@", "CDK_CLI_VERSION")):
        assert f'"{package}${{{pin}}}"' in install, package


def test_the_build_inputs_are_the_files_the_image_builds_check():
    sums = dict(reversed(line.split()) for line in (HOST / "build-inputs.sha256").read_text().splitlines())
    assert sorted(sums) == [
        "ontop-5.5.0/ontop-cli-5.5.0.zip",
        "spacy/en_core_web_sm-3.8.0-py3-none-any.whl",
        "torch/torch-2.13.0+cpu-cp312-cp312-manylinux_2_28_x86_64.whl",
    ]
    dockerfile = (REPO / "coa" / "packages" / "vkg" / "Dockerfile").read_text()
    ontop_version = re.search(r"^ARG ONTOP_VERSION=(\S+)$", dockerfile, re.M)[1]
    assert sums[f"ontop-{ontop_version}/ontop-cli-{ontop_version}.zip"] == re.search(
        r"^ARG ONTOP_SHA256=(\S+)$", dockerfile, re.M
    )[1]
    # the wheel's digest and the address the builds are given are those COA's setup guide states
    guide = (REPO / "coa" / "docs" / "cn" / "interfaces" / "dev-setup.md").read_text()
    wheel = "spacy/en_core_web_sm-3.8.0-py3-none-any.whl"
    assert f"http://172.17.0.1:8765/{wheel}#sha256={sums[wheel]}" in guide
    assert "SCL_IMAGE_ONTOP_BASE=http://172.17.0.1:8765" in guide


def test_the_pytorch_wheel_is_the_one_the_preprocessing_image_pins_and_the_fixed_value_names_it():
    sums = dict(reversed(line.split()) for line in (HOST / "build-inputs.sha256").read_text().splitlines())
    preprocessing = REPO / "coa" / "packages" / "sources" / "documents" / "preprocessing"
    # the version the image's constraints pin, for the Python and the platform the image is built for
    version = re.search(r"^torch==(\S+)$", (preprocessing / "constraints.txt").read_text(), re.M)[1]
    dockerfile = (preprocessing / "Dockerfile").read_text()
    python = re.search(r"^FROM --platform=linux/amd64 public\.ecr\.aws/lambda/python:(\d+)\.(\d+)@", dockerfile, re.M)
    tag = f"cp{python[1]}{python[2]}"
    name = f"torch/torch-{version}-{tag}-{tag}-manylinux_2_28_x86_64.whl"
    assert version.endswith("+cpu") and name in sums, name
    # The value the deployment is given: the wheel's own URL (the "+" of its name as %2B), pinned
    # to its content. Not a directory: pip ignores a page on a plain-http address that is not loopback.
    url = f"http://172.17.0.1:8765/{urllib.parse.quote(name)}#sha256={sums[name]}"
    assert "%2Bcpu" in url and not url.split("#")[0].endswith("/")
    assert f'export SCL_IMAGE_TORCH_FIND_LINKS="{url}"' in (HERE / "README.md").read_text()
    # It reaches pip as one unquoted word of the Dockerfile's two installs: nothing a shell splits or expands.
    assert dockerfile.count("${TORCH_FIND_LINKS:+--find-links ${TORCH_FIND_LINKS}}") == 2
    assert not re.search(r"""[\s"'\\$`]""", url)
    # ... and it is what the CDK app accepts over plain http: one file, on a private address, with a SHA-256.
    assert re.fullmatch(r"http://172\.17\.0\.1:8765/[^#\s]+\.whl#sha256=[a-f0-9]{64}", url)
    source = (REPO / "coa" / "infra" / "lib" / "utils" / "image-build-sources.ts").read_text()
    spec = source.split("torchFindLinks: {", 1)[1].split("},", 1)[0]
    assert 'httpOnPrivateHost: "pinned"' in spec


@pytest.mark.skipif(importlib.util.find_spec("pip") is None, reason="pip is not installed for this Python")
def test_pip_takes_a_pinned_wheel_from_find_links_and_refuses_any_other_file(tmp_path):
    """What the fixed value relies on, with the real pip: a --find-links that is one wheel's URL is a
    file to pip, not a page; the fragment's checksum is checked; a constraint on the local version
    (+cpu) is satisfied by it. Nothing leaves this machine (--no-index, a server on loopback)."""
    served = tmp_path / "served" / "torch"
    served.mkdir(parents=True)
    wheel = served / "lpcoademo-1.0+cpu-py3-none-any.whl"
    members = {
        "lpcoademo/__init__.py": b"VALUE = 1\n",
        "lpcoademo-1.0+cpu.dist-info/METADATA": b"Metadata-Version: 2.1\nName: lpcoademo\nVersion: 1.0+cpu\n",
        "lpcoademo-1.0+cpu.dist-info/WHEEL": (
            b"Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        ),
        "lpcoademo-1.0+cpu.dist-info/RECORD": b"",
    }
    with zipfile.ZipFile(wheel, "w") as archive:
        for path, data in members.items():
            archive.writestr(path, data)
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    (tmp_path / "constraints.txt").write_text("lpcoademo==1.0+cpu\n")
    server = subprocess.Popen(
        # -u: the line that names the port is written at once, not held in a buffer until the server ends
        [sys.executable, "-u", "-m", "http.server", "0", "--bind", "127.0.0.1", "--directory", str(served.parent)],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )  # fmt: skip
    try:
        started = server.stdout.readline()
        assert re.search(r"port (\d+)", started), f"the test's file server did not start: {started!r}"
        port = re.search(r"port (\d+)", started)[1]
        base = f"http://127.0.0.1:{port}/torch/lpcoademo-1.0%2Bcpu-py3-none-any.whl"

        def download(find_links, out):
            return subprocess.run(
                [sys.executable, "-m", "pip", "download", "--no-cache-dir", "--disable-pip-version-check", "-q",
                 "--no-index", "--no-deps", "-d", str(tmp_path / out), "-c", str(tmp_path / "constraints.txt"),
                 "--find-links", find_links, "lpcoademo"],
                capture_output=True, text=True, env={**os.environ, "PIP_CONFIG_FILE": os.devnull},
            )  # fmt: skip

        good = download(f"{base}#sha256={digest}", "good")
        assert good.returncode == 0, good.stderr
        assert [path.name for path in (tmp_path / "good").iterdir()] == [wheel.name]
        bad = download(f"{base}#sha256={'0' * 64}", "bad")
        assert bad.returncode != 0 and "DO NOT MATCH THE HASHES" in bad.stderr
        assert not list((tmp_path / "bad").glob("*.whl"))
    finally:
        server.terminate()
        server.wait(timeout=10)


# ---- the file service ---------------------------------------------------------------------


def test_the_file_service_starts_at_boot_and_serves_what_the_builds_ask_for():
    unit = (HOST / "lpcoa-build-inputs.service").read_text()
    assert "\nWantedBy=multi-user.target\n" in unit, "enabled means: started at every boot"
    assert "\nRestart=always\n" in unit and "\nStartLimitIntervalSec=0\n" in unit, "it waits for its address"
    assert "\nAfter=docker.service\n" in unit
    # the address, port and directory are part of the images' asset hashes
    assert (
        "\nExecStart=/usr/bin/python3 -m http.server 8765 --bind 172.17.0.1 --directory /opt/coa-build-inputs\n" in unit
    )
    assert "0.0.0.0" not in unit, "served on 172.17.0.1 only, not on the address the host has in the VPC"
    assert "\nDynamicUser=yes\n" in unit, "not as root"
    check = (HOST / "fetch-build-inputs.sh").read_text()
    assert "SERVICE=lpcoa-build-inputs.service" in check and "SERVICE_URL=http://172.17.0.1:8765" in check
    assert 'SERVED_DIR="${LPCOA_BUILD_INPUTS_DIR:-/opt/coa-build-inputs}"' in check


# ---- behaviour, with stand-ins on PATH ----------------------------------------------------


def stand_in(directory: Path, name: str, body: str) -> None:
    path = directory / name
    path.write_text("#!/bin/bash\n" + body)
    path.chmod(0o755)


@pytest.fixture
def tools(tmp_path):
    """A PATH on which every tool the toolchain check looks at reports the pinned version."""
    values = pins()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stand_in(bin_dir, "node", f'echo "v{values["NODE_VERSION"]}"\n')
    stand_in(bin_dir, "pnpm", f'echo "{values["PNPM_VERSION"]}"\n')
    stand_in(bin_dir, "uv", f'echo "uv {values["UV_VERSION"]} (x86_64-unknown-linux-gnu)"\n')
    stand_in(bin_dir, "cdk", f'echo "{values["CDK_CLI_VERSION"]} (build 0000000)"\n')
    stand_in(bin_dir, "java", 'echo \'openjdk version "17.0.13" 2024-10-15 LTS\' >&2\n')
    stand_in(bin_dir, "systemctl", "exit 0\n")
    for name in ("python3.12", "mvn", "docker", "aws", "make"):
        stand_in(bin_dir, name, "exit 0\n")

    binfmt = tmp_path / "binfmt_misc"
    binfmt.mkdir()
    (binfmt / "qemu-aarch64-static").write_text("enabled\n")

    def check():
        return subprocess.run(
            ["bash", str(HOST / "install-toolchain.sh"), "--check"], capture_output=True, text=True,
            env={**os.environ, "PATH": f"{bin_dir}:/usr/bin:/bin", "LPCOA_BINFMT_DIR": str(binfmt)},
        )  # fmt: skip

    check.bin = bin_dir
    check.binfmt = binfmt
    return check


def test_the_toolchain_check_accepts_the_pinned_versions(tools):
    done = tools()
    assert done.returncode == 0, done.stdout + done.stderr
    for line in ("ok: node 22.23.4", "ok: pnpm 10.34.5", "ok: uv 0.13.9", "ok: aws-cdk 2.1127.0", "ok: java 17"):
        assert line in done.stdout, done.stdout + done.stderr
    assert "ok: arm64 emulation is registered (qemu-aarch64-static)" in done.stdout


@pytest.mark.parametrize("handler", ["qemu-aarch64", "qemu-aarch64-static"])
def test_any_qemu_aarch64_handler_counts_as_arm64_emulation(tools, handler):
    for entry in tools.binfmt.iterdir():
        entry.unlink()
    (tools.binfmt / handler).write_text("enabled\n")
    done = tools()
    assert done.returncode == 0 and f"({handler})" in done.stdout, done.stderr


def test_the_toolchain_check_fails_without_an_arm64_handler(tools):
    for entry in tools.binfmt.iterdir():
        entry.unlink()
    (tools.binfmt / "qemu-arm").write_text("enabled\n")  # 32-bit arm is not arm64
    done = tools()
    assert done.returncode == 1 and "arm64 emulation is not registered" in done.stderr


@pytest.mark.parametrize(
    ("tool", "output", "message"),
    [
        ("node", 'echo "v24.13.0"', "node is 24.13.0, the pin is 22.23.4"),
        ("pnpm", 'echo "10.25.0"', "pnpm is 10.25.0, the pin is 10.34.5"),
        ("cdk", 'echo "2.1130.0 (build abc)"', "aws-cdk is 2.1130.0, the pin is 2.1127.0"),
        ("uv", 'echo "uv 0.13.4"', "uv is 0.13.4, the pin is 0.13.9"),
        ("cdk", "exit 127", "aws-cdk is not installed, the pin is 2.1127.0"),
        ("java", "echo 'openjdk version \"21.0.1\"' >&2", "java is not version 17"),
    ],
)
def test_the_toolchain_check_fails_on_another_version(tools, tool, output, message):
    stand_in(tools.bin, tool, output + "\n")
    done = tools()
    assert done.returncode == 1
    assert message in done.stderr


def test_the_toolchain_check_changes_nothing(tools):
    for name in ("dnf", "npm", "curl", "tar"):
        stand_in(tools.bin, name, f'echo "{name} was run" >&2\nexit 97\n')
    done = tools()
    assert "was run" not in done.stderr


def test_the_toolchain_script_rejects_unknown_arguments_and_needs_its_pins(tmp_path):
    script = str(HOST / "install-toolchain.sh")
    assert subprocess.run(["bash", script, "--force"], capture_output=True).returncode == 2
    done = subprocess.run(
        ["bash", script, "--check"], capture_output=True, text=True,
        env={**os.environ, "LPCOA_TOOLCHAIN_PINS": str(tmp_path / "absent.env")},
    )  # fmt: skip
    assert done.returncode == 1 and "cannot read the pins" in done.stderr
    incomplete = tmp_path / "pins.env"
    incomplete.write_text("NODE_VERSION=22.23.4\n")
    done = subprocess.run(
        ["bash", script, "--check"], capture_output=True, text=True,
        env={**os.environ, "LPCOA_TOOLCHAIN_PINS": str(incomplete)},
    )  # fmt: skip
    assert done.returncode == 1 and "does not set PNPM_VERSION" in done.stderr


def test_node_is_not_unpacked_without_a_checksum():
    script = (HOST / "install-toolchain.sh").read_text()
    refuse = script.index('[ -n "${NODE_SHA256:-}" ] || fail')
    fetch = script.index("curl -fsSL")
    compare = script.index('[ "$actual" = "$NODE_SHA256" ]')
    unpack = script.index("tar -xJ")
    assert refuse < fetch < compare < unpack


@pytest.fixture
def inputs(tmp_path):
    """fetch-build-inputs.sh on a host whose bucket holds two files that are not the pinned ones."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.log"
    stand_in(
        bin_dir, "aws",
        f'echo "aws $*" >>"{log}"\n'
        'for last; do :; done\n'
        'echo "not the pinned file" >"$last"\n',
    )  # fmt: skip
    stand_in(bin_dir, "systemctl", f'echo "systemctl $*" >>"{log}"\nexit 0\n')
    stand_in(bin_dir, "curl", f'echo "curl $*" >>"{log}"\nexit 0\n')
    environment = tmp_path / "buildhost.env"
    environment.write_text(
        f"LPCOA_ENV=v3\nLPCOA_COA_PREFIX=coa3\nLPCOA_REGION={REGION}\nLPCOA_ARTIFACT_BUCKET={BUCKET}\n"
    )
    served = tmp_path / "served"
    served.mkdir()

    def run(*arguments, host_env=environment):
        return subprocess.run(
            ["bash", str(HOST / "fetch-build-inputs.sh"), *arguments], capture_output=True, text=True,
            env={
                **os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "LPCOA_HOST_ENV": str(host_env), "LPCOA_BUILD_INPUTS_DIR": str(served),
            },
        )  # fmt: skip

    run.log = log
    run.served = served
    return run


def test_build_inputs_are_copied_one_by_one_from_the_environments_bucket_and_then_checked(inputs):
    done = inputs()
    calls = inputs.log.read_text().splitlines()
    files = [
        "spacy/en_core_web_sm-3.8.0-py3-none-any.whl",
        "ontop-5.5.0/ontop-cli-5.5.0.zip",
        "torch/torch-2.13.0+cpu-cp312-cp312-manylinux_2_28_x86_64.whl",  # the "+" stays a "+" in the bucket's key
    ]
    assert calls == [
        f"aws s3 cp --only-show-errors --region {REGION} s3://{BUCKET}/build-inputs/{file} {inputs.served}/{file}"
        for file in files
    ]
    # ... and a file that is not the pinned one stops it before the service is even looked at
    assert done.returncode == 1 and "are not the pinned ones" in done.stderr
    assert all((inputs.served / file).exists() for file in files)


def test_the_build_inputs_check_makes_no_aws_call_and_fails_on_an_empty_directory(inputs):
    done = inputs("--check")
    assert done.returncode == 1 and "are not the pinned ones" in done.stderr
    assert not inputs.log.exists(), "--check copies nothing"


def test_build_inputs_need_a_created_host_and_known_arguments(inputs, tmp_path):
    done = inputs(host_env=tmp_path / "absent.env")
    assert done.returncode == 1 and "not a build host" in done.stderr
    assert not inputs.log.exists()
    assert inputs("--bucket", "another").returncode == 2
