# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""``deploy-serve.sh`` deploys only the serve stack, with the same ``SCL_*`` context as ``deploy.sh``.

Without ``--exclusively`` CDK also deploys the stacks serve depends on (network, storage,
auth, authnz, namespace), and with only a few context keys those stacks synthesize from
defaults. The script runs from a copy with fake ``aws`` and ``pnpm`` first on ``PATH``
and ``SKIP_BUILD=1``; nothing here reaches AWS or builds an image.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from deploy_fixtures import PREFIX, copy_guard, release_commit

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]

_FAKE_PNPM = """#!/usr/bin/env python3
import json, os, sys
with open(os.environ["FAKE_PNPM_LOG"], "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
# `cdk synth` leaves the serve template without a deploy blocker, which the script
# inspects before it deploys (tests/unit/test_cn_deploy_blockers.py).
if "synth" in sys.argv:
    os.makedirs("infra/cdk.out", exist_ok=True)
    # The environment is the one the script passed as context (`env=<name>`).
    env_name = next(arg[len("env="):] for arg in sys.argv if arg.startswith("env="))
    stack = os.environ["SCL_PREFIX"] + "-" + env_name + "-serve"
    with open("infra/cdk.out/" + stack + ".template.json", "w") as template:
        template.write('{"Resources": {}}')
    # That stack's asset manifest, without an asset: the script runs from a git checkout, so
    # the build contexts of the synth are looked at (tests/unit/test_cn_image_context_check.py).
    with open("infra/cdk.out/" + stack + ".assets.json", "w") as assets:
        assets.write("{}")
"""

# Answers the aws calls the script relies on (account lookup, the stored deployment
# config and the optional test-databases stack before the deploy, runtime ARN and status
# after it) so it runs to the end; every other call exits 0. No deployment config is
# stored and there is no identity stack. The test-databases stack exists only when
# FAKE_TEST_DB_STACK=1, and then reports a peer VPC id and CIDR.
_FAKE_AWS = """#!/usr/bin/env bash
case "$1 $2" in
  "sts get-caller-identity") echo 123456789012 ;;
  "ssm get-parameter") echo "An error occurred (ParameterNotFound)" >&2; exit 254 ;;
  "cloudformation describe-stacks")
    case "$*" in
      *-integ-test-databases*)
        [ "${FAKE_TEST_DB_STACK:-}" = 1 ] || { echo "Stack does not exist" >&2; exit 254; }
        case "$*" in
          *VpcCidr*) echo 10.99.0.0/16 ;;
          *) echo vpc-0peer ;;
        esac ;;
      *-identity*) echo "Stack with id does not exist" >&2; exit 254 ;;
      *) echo arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/rt-1 ;;
    esac ;;
  "bedrock-agentcore-control get-agent-runtime") echo READY ;;
  *) exit 0 ;;
esac
"""


def _run_deploy_serve(
    tmp_path: Path, env_name: str = "dev", **env_overrides: str
) -> tuple[subprocess.CompletedProcess[str], Path]:
    """Run deploy-serve.sh for ``env_name``; return its result and the log of its pnpm calls."""
    scripts = tmp_path / "repo" / "scripts"
    (scripts / "lib").mkdir(parents=True)
    for name in ("deploy-serve.sh", "cn_deploy_blockers.py", "cn_image_context_check.py", "cn_deploy_config.py"):
        shutil.copy(_ROOT / "scripts" / name, scripts / name)
    for lib in ("cdk-context.sh", "image-inputs.sh", "deployment-switches.sh", "partition.sh", "resolve-region.sh"):
        shutil.copy(_ROOT / "scripts" / "lib" / lib, scripts / "lib" / lib)
    copy_guard(scripts / "lib")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for path, body in ((bin_dir / "pnpm", _FAKE_PNPM), (bin_dir / "aws", _FAKE_AWS)):
        path.write_text(body)
        path.chmod(0o755)

    pnpm_log = tmp_path / "pnpm.log"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SCL_", "AWS_", "CDK_"))}
    env.update(
        {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "FAKE_PNPM_LOG": str(pnpm_log),
            "SKIP_BUILD": "1",
            # The deployment is named and the copy is a release checkout (deploy_fixtures.py).
            "SCL_PREFIX": PREFIX,
            "SCL_EXPECT_COMMIT": release_commit(tmp_path / "repo"),
            **env_overrides,
        }
    )
    result = subprocess.run(
        ["bash", str(scripts / "deploy-serve.sh"), env_name],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    return result, pnpm_log


def _deploy_serve(tmp_path: Path, env_name: str = "dev", **env_overrides: str) -> list[str]:
    """Run deploy-serve.sh; return the argv of its ``cdk deploy`` call."""
    result, pnpm_log = _run_deploy_serve(tmp_path, env_name, **env_overrides)
    assert result.returncode == 0, result.stdout + result.stderr

    calls = [json.loads(line) for line in pnpm_log.read_text().splitlines()]
    deploys = [argv for argv in calls if "deploy" in argv and "cdk" in argv]
    assert len(deploys) == 1, calls
    return deploys[0]


def _context(argv: list[str]) -> list[str]:
    return [argv[i + 1] for i, arg in enumerate(argv) if arg == "--context"]


def test_deploys_only_the_serve_stack(tmp_path: Path) -> None:
    argv = _deploy_serve(tmp_path)
    assert argv[argv.index("deploy") + 1] == "coa3-dev-serve"
    assert "--exclusively" in argv


# What a deploy into a VPC it is handed by ID is given: variable, context key, value.
_VPC_BY_ID = (
    ("SCL_VPC_ID", "vpc_id", "vpc-0123456789abcdef0"),
    ("SCL_VPC_CIDR_BLOCK", "vpc_cidr_block", "10.1.0.0/16"),
    ("SCL_VPC_AZS", "vpc_azs", "cn-northwest-1a,cn-northwest-1b"),
    ("SCL_VPC_PUBLIC_SUBNET_IDS", "vpc_public_subnet_ids", "subnet-0a00000000000001a,subnet-0b00000000000001b"),
    ("SCL_VPC_PRIVATE_SUBNET_IDS", "vpc_private_subnet_ids", "subnet-0a00000000000002a,subnet-0b00000000000002b"),
    ("SCL_VPC_PRIVATE_ROUTE_TABLE_IDS", "vpc_private_route_table_ids", "rtb-0a00000000000003a"),
    ("SCL_EXECUTE_API_VPC_ENDPOINT_ID", "execute_api_vpc_endpoint_id", "vpce-0123456789abcdef0"),
)


def test_everything_that_describes_the_vpc_to_deploy_into_reaches_the_app(tmp_path: Path) -> None:
    context = _context(_deploy_serve(tmp_path, **{variable: value for variable, _, value in _VPC_BY_ID}))
    for _, key, value in _VPC_BY_ID:
        assert f"{key}={value}" in context
    assert not any(pair.startswith("vpc_cidr=") for pair in context)


@pytest.mark.parametrize("left_out", [variable for variable, _, _ in _VPC_BY_ID])
def test_a_vpc_variable_that_is_not_set_adds_no_key(tmp_path: Path, left_out: str) -> None:
    """Each is forwarded on its own: an empty or missing one is the app's to refuse, not a default's to fill."""
    given = {variable: ("" if variable == left_out else value) for variable, _, value in _VPC_BY_ID}
    context = _context(_deploy_serve(tmp_path, **given))
    for variable, key, value in _VPC_BY_ID:
        if variable == left_out:
            assert not any(pair.startswith(f"{key}=") for pair in context)
        else:
            assert f"{key}={value}" in context


def test_the_cidr_of_a_vpc_the_network_stack_owns_is_forwarded(tmp_path: Path) -> None:
    """An environment whose network stack created its VPC on a CIDR keeps it only while this key is on every deploy."""
    context = _context(_deploy_serve(tmp_path, SCL_VPC_CIDR="10.1.0.0/16"))
    assert "vpc_cidr=10.1.0.0/16" in context
    assert not any(pair.startswith(("vpc_id=", "vpc_cidr_block=", "vpc_azs=", "vpc_p")) for pair in context)
    text = (_ROOT / "scripts" / "lib" / "cdk-context.sh").read_text()
    assert '[ -n "${SCL_VPC_CIDR:-}" ]      && CONTEXT+=(--context "vpc_cidr=$SCL_VPC_CIDR")\n' in text


def test_scl_settings_reach_the_serve_deploy(tmp_path: Path) -> None:
    argv = _deploy_serve(
        tmp_path,
        SCL_PREFIX="acme",
        SCL_VPC_ID="vpc-0abc",
        SCL_VPC_CIDR="10.40.0.0/16",
        SCL_RESOLVE_TIMEOUT_SECONDS="120",
        SCL_DEEP_REASONING_STABILITY_STEPS="3",
        SCL_DEEP_REASONING_ONTOLOGY_TIMEOUT_SECONDS="20",
        SCL_NEPTUNE_TIMEOUT_SECONDS="25",
        SCL_NL2SQL_GRAPH_EXPAND="false",
    )
    assert argv[argv.index("deploy") + 1] == "acme-dev-serve"
    assert "--exclusively" in argv
    context = _context(argv)
    assert "resource_prefix=acme" in context
    assert "vpc_id=vpc-0abc" in context
    assert "vpc_cidr=10.40.0.0/16" in context
    assert "resolve_timeout_s=120" in context
    assert "deep_reasoning_stability_steps=3" in context
    assert "deep_reasoning_ontology_timeout_s=20" in context
    assert "neptune_timeout_s=25" in context
    assert "serve_nl2sql_graph_expand=false" in context


def test_unset_settings_add_no_context_beyond_the_deployment_and_image(tmp_path: Path) -> None:
    context = _context(_deploy_serve(tmp_path))
    # The prefix is always passed: the CDK app is never left to fall back to a prefix of its own.
    assert [c.split("=", 1)[0] for c in context] == ["env", "context_manager_image_uri", "resource_prefix"]
    assert f"resource_prefix={PREFIX}" in context


def test_the_image_tag_is_the_release_version_and_the_commit(tmp_path: Path) -> None:
    """One version for both products: the tag starts with the repository's VERSION, the commit keeps it immutable."""
    context = _context(_deploy_serve(tmp_path))
    version = (_ROOT.parent / "VERSION").read_text().strip()
    commit = subprocess.run(
        ["git", "-C", str(tmp_path / "repo"), "rev-parse", "--short", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    image = next(c for c in context if c.startswith("context_manager_image_uri="))
    assert image.endswith(f"/coa3-dev-context-manager:v{version}-{commit}")


def test_an_explicit_image_tag_is_used_as_given(tmp_path: Path) -> None:
    context = _context(_deploy_serve(tmp_path, IMAGE_TAG="hotfix-7"))
    assert any(c.endswith("/coa3-dev-context-manager:hotfix-7") for c in context)


def test_without_the_version_file_no_image_is_named(tmp_path: Path) -> None:
    scripts = tmp_path / "repo" / "scripts"
    (scripts / "lib").mkdir(parents=True)
    shutil.copy(_ROOT / "scripts" / "deploy-serve.sh", scripts / "deploy-serve.sh")
    copy_guard(scripts / "lib")
    (tmp_path / "VERSION").unlink()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SCL_", "AWS_", "CDK_", "IMAGE_"))}
    env.update({"SCL_PREFIX": PREFIX, "SCL_EXPECT_COMMIT": release_commit(tmp_path / "repo")})
    result = subprocess.run(
        ["bash", str(scripts / "deploy-serve.sh"), "dev"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 1
    assert "cannot read the release version" in result.stderr


def test_peering_context_from_the_test_databases_stack_reaches_the_serve_deploy(tmp_path: Path) -> None:
    # serve-stack builds cross-VPC JDBC egress rules from jdbc_peer_cidrs, so a serve
    # deploy without it would delete the rules an earlier `make deploy` created.
    context = _context(_deploy_serve(tmp_path, FAKE_TEST_DB_STACK="1"))
    assert "jdbc_peer_vpc_id=vpc-0peer" in context
    assert "jdbc_peer_cidrs=10.99.0.0/16" in context


def test_explicit_peering_variables_win_over_the_stack_lookup(tmp_path: Path) -> None:
    context = _context(_deploy_serve(tmp_path, SCL_JDBC_PEER_VPC_ID="vpc-0mine", SCL_JDBC_PEER_CIDRS="10.50.0.0/16"))
    assert "jdbc_peer_vpc_id=vpc-0mine" in context
    assert "jdbc_peer_cidrs=10.50.0.0/16" in context


# ── how much `cdk deploy` asks: a setting, not the environment's name ─────────


@pytest.mark.parametrize("env_name", ["dev", "prod", "production", "v3"])
def test_approval_does_not_follow_from_the_environments_name(tmp_path: Path, env_name: str) -> None:
    """``never`` by default, also for an environment called prod or production."""
    argv = _deploy_serve(tmp_path, env_name)
    assert [a for a in argv if a.startswith("--require-approval")] == ["--require-approval=never"]


@pytest.mark.parametrize("mode", ["never", "broadening", "any-change"])
def test_approval_is_what_scl_require_approval_says(tmp_path: Path, mode: str) -> None:
    argv = _deploy_serve(tmp_path, "v3", SCL_REQUIRE_APPROVAL=mode)
    assert [a for a in argv if a.startswith("--require-approval")] == [f"--require-approval={mode}"]


def test_an_unknown_approval_mode_stops_before_any_deploy(tmp_path: Path) -> None:
    result, pnpm_log = _run_deploy_serve(tmp_path, "v3", SCL_REQUIRE_APPROVAL="prod")
    assert result.returncode == 2, result.stdout + result.stderr
    assert 'SCL_REQUIRE_APPROVAL must be never, broadening or any-change, got "prod"' in result.stderr
    calls = [json.loads(line) for line in pnpm_log.read_text().splitlines()] if pnpm_log.exists() else []
    assert not [argv for argv in calls if "deploy" in argv and "cdk" in argv]


def test_no_deploy_script_compares_the_environments_name_with_a_literal() -> None:
    """The environment's name is a name; how much `cdk deploy` asks is an explicit setting."""
    literal = re.compile(r"""\$\{?ENV\}?"?\s*(?:=|==|!=)\s*"?[A-Za-z]""")
    offenders = [
        f"{script.name}:{number}: {line.strip()}"
        for script in sorted((_ROOT / "scripts").glob("*.sh"))
        for number, line in enumerate(script.read_text().splitlines(), 1)
        if literal.search(line) and not line.lstrip().startswith("#")
    ]
    assert offenders == []
