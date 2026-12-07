# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""scripts/cn-synth.sh synthesizes for the region it is given, or fails.

The CDK CLI overwrites ``CDK_DEFAULT_REGION`` with the region it resolves itself, so a
command that sets only that variable synthesizes us-east-1 and exits 0. The script sets
all three region variables, blocks every credential source, and refuses a result whose
network template is not for the requested region's partition.

A fake ``pnpm`` stands in for the CDK CLI: it records the environment it was given and
writes a network template for the partition the test tells it to. Nothing reaches AWS.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / "scripts" / "cn-synth.sh"

# Writes `<outdir>/coa-dev-network.template.json` with FAKE_ENDPOINTS endpoints, the
# first FAKE_CN_NAMES of them with a cn. service name; exits FAKE_RC before writing if set.
_FAKE_PNPM = r"""#!/bin/bash
{
  echo "ARGS $*"
  echo "AWS_REGION=${AWS_REGION-<unset>}"
  echo "AWS_DEFAULT_REGION=${AWS_DEFAULT_REGION-<unset>}"
  echo "CDK_DEFAULT_REGION=${CDK_DEFAULT_REGION-<unset>}"
  echo "AWS_PROFILE=${AWS_PROFILE-<unset>}"
  echo "AWS_ACCESS_KEY_ID=${AWS_ACCESS_KEY_ID-<unset>}"
  echo "AWS_SECRET_ACCESS_KEY=${AWS_SECRET_ACCESS_KEY-<unset>}"
  echo "AWS_SESSION_TOKEN=${AWS_SESSION_TOKEN-<unset>}"
  echo "CDK_DEFAULT_ACCOUNT=${CDK_DEFAULT_ACCOUNT-<unset>}"
  echo "AWS_EC2_METADATA_DISABLED=${AWS_EC2_METADATA_DISABLED-<unset>}"
  echo "AWS_CONFIG_FILE=${AWS_CONFIG_FILE-<unset>}"
  echo "AWS_SHARED_CREDENTIALS_FILE=${AWS_SHARED_CREDENTIALS_FILE-<unset>}"
  echo "SCL_VECTOR_STORE=${SCL_VECTOR_STORE-<unset>}"
  echo "PWD=$PWD"
} > "$FAKE_PNPM_LOG"
if [ -n "${FAKE_RC:-}" ]; then echo "Error: synth exploded" >&2; exit "$FAKE_RC"; fi
out=""
while [ $# -gt 0 ]; do [ "$1" = "--output" ] && out="$2"; shift; done
mkdir -p "$out"
{
  printf '{"Resources":{'
  i=0
  while [ "$i" -lt "${FAKE_ENDPOINTS:-3}" ]; do
    [ "$i" -gt 0 ] && printf ','
    if [ "$i" -lt "${FAKE_CN_NAMES:-0}" ]; then name="cn.com.amazonaws.x.sts"; else name="com.amazonaws.x.logs"; fi
    printf '"E%s":{"Type":"AWS::EC2::VPCEndpoint","Properties":{"ServiceName":"%s"}}' "$i" "$name"
    i=$((i + 1))
  done
  printf '}}'
} > "$out/coa-dev-network.template.json"
echo '{}' > "$out/coa-dev-storage.template.json"
exit 0
"""


# The deployment every synth names: the app has no default prefix or environment.
_NAMES = ("resource_prefix=coa3", "env=v3")
_STAND_INS = (
    "--context entry_eip_allocation_id=eipalloc-0123456789abcdef0"
    " --context entry_ip_address=203.0.113.10"
    " --context launchpad_origin=https://203.0.113.20:8443"
)


def _run(tmp_path: Path, *args: str, **env_overrides: str) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    pnpm = bin_dir / "pnpm"
    pnpm.write_text(_FAKE_PNPM)
    pnpm.chmod(0o755)
    log = tmp_path / "pnpm.log"
    env = dict(os.environ)
    env.update(
        {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "FAKE_PNPM_LOG": str(log),
            "TMPDIR": str(tmp_path),
            **env_overrides,
        }
    )
    result = subprocess.run(["bash", str(_SCRIPT), *args], env=env, capture_output=True, text=True, check=False)
    seen: dict[str, str] = {}
    if log.exists():
        for line in log.read_text().splitlines():
            key, _, value = line.partition("=") if not line.startswith("ARGS ") else ("ARGS", "", line[5:])
            seen[key] = value
    return result, seen


def test_china_synth_sets_all_three_region_variables_and_blocks_every_credential_source(tmp_path: Path) -> None:
    result, seen = _run(
        tmp_path,
        "cn-northwest-1",
        *_NAMES,
        FAKE_CN_NAMES="2",
        # A caller environment that would otherwise select another region and real credentials.
        AWS_REGION="us-east-1",
        AWS_DEFAULT_REGION="us-east-1",
        CDK_DEFAULT_REGION="us-east-1",
        CDK_DEFAULT_ACCOUNT="123456789012",
        AWS_PROFILE="someone",
        AWS_ACCESS_KEY_ID="x",
        AWS_SECRET_ACCESS_KEY="y",
        AWS_SESSION_TOKEN="z",
        SCL_VECTOR_STORE="aoss",
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "OK — 2 stacks for cn-northwest-1 (aws-cn)" in result.stdout
    for name in ("AWS_REGION", "AWS_DEFAULT_REGION", "CDK_DEFAULT_REGION"):
        assert seen[name] == "cn-northwest-1"
    for name in (
        "AWS_PROFILE",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "CDK_DEFAULT_ACCOUNT",
        "SCL_VECTOR_STORE",
    ):
        assert seen[name] == "<unset>", name
    assert seen["AWS_EC2_METADATA_DISABLED"] == "true"
    assert seen["AWS_CONFIG_FILE"] == "/dev/null"
    assert seen["AWS_SHARED_CREDENTIALS_FILE"] == "/dev/null"
    assert seen["PWD"] == str(_ROOT / "infra")
    assert seen["ARGS"].startswith("exec cdk synth --quiet --output ")


def test_context_pairs_and_the_output_directory_reach_the_cdk_cli(tmp_path: Path) -> None:
    out = tmp_path / "out"

    result, seen = _run(
        tmp_path, "-o", str(out), "cn-northwest-1", *_NAMES, "vector_store=aoss", "edge_waf=false", FAKE_CN_NAMES="1"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert f"--output {out} " in seen["ARGS"]
    assert seen["ARGS"].endswith(
        "--context resource_prefix=coa3 --context env=v3 --context vector_store=aoss --context edge_waf=false "
        + _STAND_INS
    )
    assert (out / "coa-dev-network.template.json").exists()


def test_a_china_request_that_synthesized_a_commercial_template_fails(tmp_path: Path) -> None:
    """What `CDK_DEFAULT_REGION=cn-northwest-1 cdk synth` alone produces: us-east-1 templates, exit 0."""
    result, _ = _run(tmp_path, "cn-northwest-1", *_NAMES, FAKE_CN_NAMES="0")

    assert result.returncode == 3
    assert "this is not a China synth" in result.stderr


def test_a_commercial_request_that_synthesized_a_china_template_fails(tmp_path: Path) -> None:
    result, _ = _run(tmp_path, "us-east-1", *_NAMES, FAKE_CN_NAMES="1")

    assert result.returncode == 3
    assert "this is a China synth" in result.stderr


def test_a_commercial_synth_passes_with_no_china_service_name(tmp_path: Path) -> None:
    result, seen = _run(tmp_path, "us-west-2", *_NAMES, FAKE_CN_NAMES="0")

    assert result.returncode == 0, result.stdout + result.stderr
    assert seen["AWS_REGION"] == "us-west-2"
    assert "(aws); 3 VPC endpoints, 0 with a cn. service name" in result.stdout


def test_a_failed_synth_is_exit_1_with_the_first_error_line(tmp_path: Path) -> None:
    result, _ = _run(tmp_path, "cn-northwest-1", *_NAMES, FAKE_RC="1")

    assert result.returncode == 1
    assert "cdk synth failed (exit 1)" in result.stderr
    assert "Error: synth exploded" in result.stderr


def test_a_template_without_endpoints_cannot_prove_the_partition(tmp_path: Path) -> None:
    result, _ = _run(tmp_path, "cn-northwest-1", *_NAMES, FAKE_ENDPOINTS="0")

    assert result.returncode == 3
    assert "the partition cannot be proven" in result.stderr


@pytest.mark.parametrize("args", [(), ("not-a-region", *_NAMES), ("cn-northwest-1", *_NAMES, "vector_store")])
def test_usage_errors(tmp_path: Path, args: tuple[str, ...]) -> None:
    result, seen = _run(tmp_path, *args)

    assert result.returncode == 2
    assert not seen, "the CDK CLI must not run on a usage error"


# ── The synth names its deployment ───────────────────────────────────────────
# The app has no default prefix or environment (infra/lib/utils/deployment-name.ts).
# The script says so itself, before the CDK CLI starts.


@pytest.mark.parametrize(
    ("names", "missing"),
    [
        ((), "resource_prefix"),
        (("env=v3",), "resource_prefix"),
        (("resource_prefix=coa3",), "env"),
        (("resource_prefix=", "env=v3"), "resource_prefix"),
        (("resource_prefix=coa3", "env="), "env"),
        # Another key that only ends like the name does not name the deployment.
        (("resource_prefix=coa3", "my_env=v3"), "env"),
    ],
)
def test_a_synth_without_both_names_is_a_usage_error(tmp_path: Path, names: tuple[str, ...], missing: str) -> None:
    result, seen = _run(tmp_path, "cn-northwest-1", *names, "vector_store=aoss")

    assert result.returncode == 2
    assert f"no {missing}=<...> given, and the app has no default prefix or environment" in result.stderr
    assert not seen, "the CDK CLI must not run without a named deployment"


def test_the_names_reach_the_cdk_cli(tmp_path: Path) -> None:
    result, seen = _run(tmp_path, "cn-northwest-1", "env=v3", "resource_prefix=coa3", FAKE_CN_NAMES="1")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "--context env=v3 --context resource_prefix=coa3 " in seen["ARGS"]


# ── The address inputs ───────────────────────────────────────────────────────
# The identity stack takes the entry's Elastic IP and the Launchpad origin as inputs
# and refuses to synthesize without them. A credentialless synth has no such
# addresses: each one not given gets a stand-in from the documentation ranges.


def test_address_inputs_not_given_get_stand_ins_and_the_output_says_so(tmp_path: Path) -> None:
    result, seen = _run(tmp_path, "cn-northwest-1", *_NAMES, FAKE_CN_NAMES="1")

    assert result.returncode == 0, result.stdout + result.stderr
    assert seen["ARGS"].endswith("--context resource_prefix=coa3 --context env=v3 " + _STAND_INS)
    assert "stand-in addresses (not for deployment): entry_eip_allocation_id=eipalloc-0123456789abcdef0" in (
        result.stdout
    )


def test_an_address_input_the_caller_gives_is_not_replaced(tmp_path: Path) -> None:
    result, seen = _run(
        tmp_path,
        "cn-northwest-1",
        *_NAMES,
        "entry_ip_address=198.51.100.7",
        "entry_eip_allocation_id=eipalloc-0aaaaaaaaaaaaaaaa",
        "launchpad_origin=https://198.51.100.9:8443",
        FAKE_CN_NAMES="1",
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "203.0.113." not in seen["ARGS"]
    assert seen["ARGS"].count("--context entry_ip_address=") == 1
    assert "stand-in addresses" not in result.stdout


def test_the_stand_ins_are_documentation_addresses(tmp_path: Path) -> None:
    """RFC 5737 TEST-NET-3: never a real address, so a stand-in cannot be mistaken for one."""
    text = _SCRIPT.read_text()

    assert '"entry_ip_address=203.0.113.10"' in text
    assert '"launchpad_origin=https://203.0.113.20:8443"' in text
    assert '"entry_eip_allocation_id=eipalloc-0123456789abcdef0"' in text
