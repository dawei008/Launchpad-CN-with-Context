# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The package index for Lambda bundling on the deploy path (docs/cn/interfaces/dev-setup.md §6.4).

During a synth the CDK app installs the dependencies of every bundled Python
function on the deploy host with ``uv pip install --no-config --require-hashes``
(infra/lib/utils/python-bundling.ts). ``--no-config`` ignores uv's configuration
files, not its environment: the index comes from ``UV_DEFAULT_INDEX``. The deploy
scripts put ``SCL_BUNDLING_PIP_INDEX_URL`` there for their ``cdk`` commands and for
nothing else they run. Unset, nothing changes.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS = _ROOT / "scripts"
_MIRROR = "https://pypi.tuna.tsinghua.edu.cn/simple"
_CHINA = "cn-northwest-1"


def _load(name: str):  # type: ignore[no-untyped-def]
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(f"{name}.py"))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_deploy_harness = _load("test_deploy_partition_switches")
_serve_harness = _load("test_deploy_serve_context")

# Logs, for every pnpm call, the index variables it was started with and its arguments.
_FAKE_PNPM = """#!/usr/bin/env python3
import json, os, sys
with open(os.environ["ENV_LOG"], "a") as log:
    seen = {name: os.environ.get(name) for name in ("UV_DEFAULT_INDEX", "UV_INDEX_URL", "PIP_INDEX_URL")}
    log.write(json.dumps({"argv": sys.argv[1:], "env": seen}) + "\\n")
if "synth" in sys.argv:
    os.makedirs("infra/cdk.out", exist_ok=True)
    for stack in (os.environ["SCL_PREFIX"] + "-dev-network", os.environ["SCL_PREFIX"] + "-dev-serve"):
        with open("infra/cdk.out/" + stack + ".template.json", "w") as template:
            template.write('{"Resources": {}}')
        # The stack's asset manifest, without an asset: the scripts run from a git checkout,
        # so the build contexts of the synth are looked at (test_cn_image_context_check.py).
        with open("infra/cdk.out/" + stack + ".assets.json", "w") as assets:
            assets.write("{}")
"""


def _is_cdk(call: dict) -> bool:  # type: ignore[type-arg]
    return "cdk" in call["argv"]


def _run(
    tmp_path: Path, script: str, region: str, *args: str, **overrides: str
) -> tuple[subprocess.CompletedProcess[str], list[dict]]:  # type: ignore[type-arg]
    harness = _deploy_harness
    scripts = harness._copy_repo(
        tmp_path, script, "cn_deploy_blockers.py", "cn_image_context_check.py", "cn_deploy_config.py"
    )
    harness._write_executable(scripts / "preflight-deploy.sh", "#!/bin/bash\nexit 0\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    aws = _serve_harness._FAKE_AWS if script == "deploy-serve.sh" else harness._FAKE_AWS
    harness._write_executable(bin_dir / "aws", aws)
    harness._write_executable(bin_dir / "pnpm", _FAKE_PNPM)
    env = harness._env(tmp_path, bin_dir, region, CDK_DOCKER="docker", SKIP_BUILD="1", **overrides)
    for name in ("UV_DEFAULT_INDEX", "UV_INDEX_URL", "PIP_INDEX_URL"):
        if name not in overrides:
            env.pop(name, None)
    env["ENV_LOG"] = str(tmp_path / "env.log")
    result = subprocess.run(
        ["bash", str(scripts / script), "dev", *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    log = tmp_path / "env.log"
    calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    return result, calls


def test_deploy_gives_the_mirror_to_every_cdk_command_and_to_nothing_else(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, "deploy.sh", _CHINA, "--publish-assets-first", SCL_BUNDLING_PIP_INDEX_URL=_MIRROR)

    assert result.returncode == 0, result.stdout + result.stderr
    cdk = [call for call in calls if _is_cdk(call)]
    assert [next(a for a in call["argv"] if a in ("synth", "publish-assets", "deploy")) for call in cdk] == [
        "synth",
        "publish-assets",
        "deploy",
    ]
    assert all(call["env"]["UV_DEFAULT_INDEX"] == _MIRROR for call in cdk)
    others = [call for call in calls if not _is_cdk(call)]
    assert [call["argv"][0] for call in others] == ["install", "nx"]
    # Not exported: a later `uv sync` in such a script would rewrite uv.lock with it.
    assert all(call["env"]["UV_DEFAULT_INDEX"] is None for call in others)
    # pip's variable is not what uv reads, and is not set.
    assert all(call["env"]["PIP_INDEX_URL"] is None for call in calls)
    # It is no CDK context: it names no asset and changes no template.
    assert all(_MIRROR not in argument for call in calls for argument in call["argv"])
    assert "SCL_BUNDLING_PIP_INDEX_URL is not set" not in result.stderr


def test_deploy_serve_gives_the_mirror_to_its_synth_and_its_deploy(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, "deploy-serve.sh", _CHINA, SCL_BUNDLING_PIP_INDEX_URL=_MIRROR)

    assert result.returncode == 0, result.stdout + result.stderr
    cdk = [call for call in calls if _is_cdk(call)]
    assert len(cdk) == 2 and "synth" in cdk[0]["argv"] and "deploy" in cdk[1]["argv"]
    assert all(call["env"]["UV_DEFAULT_INDEX"] == _MIRROR for call in cdk)
    assert all(call["env"]["UV_DEFAULT_INDEX"] is None for call in calls if not _is_cdk(call))


@pytest.mark.parametrize("script", ["deploy.sh", "deploy-serve.sh"])
def test_without_the_input_no_command_gets_an_index(tmp_path: Path, script: str) -> None:
    result, calls = _run(tmp_path, script, _CHINA)

    assert result.returncode == 0, result.stdout + result.stderr
    assert any(_is_cdk(call) for call in calls)
    assert all(call["env"] == {"UV_DEFAULT_INDEX": None, "UV_INDEX_URL": None, "PIP_INDEX_URL": None} for call in calls)
    # The operator is told once what the synth is about to do.
    assert result.stderr.count("SCL_BUNDLING_PIP_INDEX_URL is not set") == 1


def test_an_index_the_caller_exported_is_left_as_it_is(tmp_path: Path) -> None:
    """The stock behaviour: uv reads the caller's UV_DEFAULT_INDEX. The scripts neither drop nor replace it."""
    result, calls = _run(tmp_path, "deploy.sh", _CHINA, UV_DEFAULT_INDEX="https://mirror.cn.example/simple")

    assert result.returncode == 0, result.stdout + result.stderr
    assert all(call["env"]["UV_DEFAULT_INDEX"] == "https://mirror.cn.example/simple" for call in calls)
    assert "SCL_BUNDLING_PIP_INDEX_URL is not set" not in result.stderr


def test_the_input_wins_over_an_exported_index_for_the_cdk_commands_only(tmp_path: Path) -> None:
    result, calls = _run(
        tmp_path,
        "deploy.sh",
        _CHINA,
        SCL_BUNDLING_PIP_INDEX_URL=_MIRROR,
        UV_DEFAULT_INDEX="https://mirror.cn.example/simple",
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert {call["env"]["UV_DEFAULT_INDEX"] for call in calls if _is_cdk(call)} == {_MIRROR}
    assert {call["env"]["UV_DEFAULT_INDEX"] for call in calls if not _is_cdk(call)} == {
        "https://mirror.cn.example/simple"
    }


@pytest.mark.parametrize(
    "value",
    [
        "http://pypi.tuna.tsinghua.edu.cn/simple",  # not https
        "pypi.tuna.tsinghua.edu.cn/simple",
        "https://user:secret@mirror.cn.example/simple",  # credentials would reach logs and process lists
        "https://mirror.cn.example/simple?x=1",
        "https://mirror.cn.example/simple index",
        "https://mirror.cn.example/$(id)",
        "https://mirror.cn.example/`id`",
        'https://mirror.cn.example/"',
        "https://",
    ],
)
@pytest.mark.parametrize("script", ["deploy.sh", "deploy-serve.sh"])
def test_a_value_that_is_not_a_plain_https_index_stops_the_script_before_any_command(
    tmp_path: Path, script: str, value: str
) -> None:
    result, calls = _run(tmp_path, script, _CHINA, SCL_BUNDLING_PIP_INDEX_URL=value)

    assert result.returncode == 1
    assert "SCL_BUNDLING_PIP_INDEX_URL must be the https:// address of a package index" in result.stderr
    assert calls == []


@pytest.mark.parametrize(
    "value",
    [
        _MIRROR,
        "https://mirrors.aliyun.com/pypi/simple/",
        "https://mirror.cn.example:8443/root/pypi/+simple/",
        "https://mirror.cn.example",
    ],
)
def test_plain_https_indexes_are_accepted(value: str) -> None:
    script = (
        f'source "{_SCRIPTS}/lib/partition.sh"; source "{_SCRIPTS}/lib/deployment-switches.sh"; coa_bundling_index_ok'
    )
    env = {**os.environ, "SCL_BUNDLING_PIP_INDEX_URL": value}
    assert subprocess.run(["bash", "-c", script], env=env, check=False).returncode == 0


def _code(script: str) -> list[str]:
    lines = (_SCRIPTS / script).read_text().splitlines()
    return [line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")]


@pytest.mark.parametrize("script", ["deploy.sh", "deploy-serve.sh"])
def test_the_index_is_exported_after_everything_else_and_before_the_first_cdk_command(script: str) -> None:
    code = _code(script)
    export = [i for i, line in enumerate(code) if line == "coa_export_bundling_index"]
    assert len(export) == 1, script
    cdk = [i for i, line in enumerate(code) if re.search(r"\bexec cdk\b", line)]
    assert cdk and export[0] < cdk[0]
    # Every other pnpm command (install, the build) runs before the export.
    other_pnpm = [i for i, line in enumerate(code) if re.match(r"pnpm\b", line) and i not in cdk]
    assert other_pnpm and max(other_pnpm) < export[0]


@pytest.mark.parametrize("script", ["deploy.sh", "deploy-serve.sh", "lib/cdk-context.sh", "lib/image-inputs.sh"])
def test_the_deploy_path_runs_no_uv_command_that_could_rewrite_the_lock(script: str) -> None:
    """The only uv on the deploy path is the bundling's `uv pip install --target`, which reads no uv.lock."""
    code = _code(script)
    assert not [line for line in code if re.search(r"(^|[\s;&|(])uv\s+(sync|lock|run|add|remove|export|venv)\b", line)]
    exports = [line for line in code if re.search(r"\bexport\s+(UV_DEFAULT_INDEX|UV_INDEX_URL|PIP_INDEX_URL)\b", line)]
    # One place sets it, inside the function the scripts call late.
    expected = ['export UV_DEFAULT_INDEX="$SCL_BUNDLING_PIP_INDEX_URL"'] if script == "lib/cdk-context.sh" else []
    assert exports == expected


_BUNDLING = (_ROOT / "infra" / "lib" / "utils" / "python-bundling.ts").read_text()


def test_the_bundling_command_is_the_one_this_input_is_built_for() -> None:
    """If the stock bundling stops using uv, or names an index itself, the input no longer does what it says."""
    assert "`uv pip install --no-config --require-hashes ${flags} -r ${reqFile}`" in _BUNDLING
    start, end = (
        _BUNDLING.index("export function _uvInstallCommand"),
        _BUNDLING.index("export function _pipInstallCommand"),
    )
    assert "--index" not in _BUNDLING[start:end] and "--default-index" not in _BUNDLING[start:end]
    assert "UV_DEFAULT_INDEX" not in _BUNDLING and "UV_INDEX" not in _BUNDLING
    # The asset is named by a hash of sources, lock and constraints: nothing of the environment enters it.
    hash_function = _BUNDLING[_BUNDLING.index("export function _computeSourceHash") :]
    assert "process.env" not in hash_function


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv is not installed")
def test_uv_takes_the_index_from_the_environment_although_it_is_told_to_read_no_config(tmp_path: Path) -> None:
    """The fact the whole input rests on, against the installed uv. No network: the index is a closed local port."""
    lock = tmp_path / "requirements.lock.txt"
    lock.write_text(
        "idna==3.10 \\\n    --hash=sha256:946d195a0d259cbba61165e88e65941f16e9b36ea6ddb97f00452bd8b53b12a2\n"
    )
    command = [
        "uv", "pip", "install", "--no-config", "--require-hashes", "--target", str(tmp_path / "out"),
        "--python-platform", "x86_64-manylinux2014", "--python-version", "3.12", "--only-binary", ":all:",
        "-q", "--no-cache", "-r", str(lock),
    ]  # fmt: skip
    env = {k: v for k, v in os.environ.items() if k not in ("UV_INDEX_URL", "UV_INDEX", "PIP_INDEX_URL")}
    env.update({"UV_DEFAULT_INDEX": "http://127.0.0.1:9/simple", "UV_HTTP_RETRIES": "0", "UV_OFFLINE": "0"})
    result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=120, check=False)

    assert result.returncode != 0
    assert "http://127.0.0.1:9/simple/idna/" in result.stderr


@pytest.mark.parametrize(
    ("env", "said"),
    [
        ({}, True),
        ({"SCL_BUNDLING_PIP_INDEX_URL": _MIRROR}, False),
        ({"UV_DEFAULT_INDEX": _MIRROR}, False),
        ({"UV_INDEX_URL": _MIRROR}, False),
        # pip's variable does not reach uv: the notice stays.
        ({"PIP_INDEX_URL": _MIRROR}, True),
    ],
)
def test_the_notice_is_given_without_any_index_uv_would_read(env: dict[str, str], said: bool) -> None:
    script = (
        f'source "{_SCRIPTS}/lib/partition.sh"; source "{_SCRIPTS}/lib/deployment-switches.sh"; '
        "coa_bundling_mirror_notice"
    )
    names = ("SCL_BUNDLING_PIP_INDEX_URL", "UV_DEFAULT_INDEX", "UV_INDEX_URL", "PIP_INDEX_URL")
    clean = {k: v for k, v in os.environ.items() if k not in names}
    result = subprocess.run(["bash", "-c", script], env={**clean, **env}, capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert ("SCL_BUNDLING_PIP_INDEX_URL is not set" in result.stderr) == said
    assert result.stdout == ""


@pytest.mark.parametrize("script", ["deploy.sh", "deploy-serve.sh"])
def test_both_deploy_scripts_give_the_notice(script: str) -> None:
    assert re.search(r"^coa_bundling_mirror_notice$", (_SCRIPTS / script).read_text(), re.M)
