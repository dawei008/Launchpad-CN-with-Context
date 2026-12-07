# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The deploy, preflight and destroy scripts and the deployment switches.

A deployment has no edge-waf stack in ``us-east-1``, never calls ECR Public's token
API or Bedrock and has no SMUS admin role to check. The switches come from
``scripts/lib/deployment-switches.sh`` (the shell twin of
``infra/lib/utils/deployment-switches.ts``); no script tests the region itself.

Every script runs from a copy whose sibling checks are stubs, with a fake ``aws``
first on ``PATH`` that records its calls. Nothing here reaches AWS.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from deploy_fixtures import PREFIX, copy_guard, release_commit

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS = _ROOT / "scripts"
_LIBS = (
    "cdk-context.sh",
    "image-inputs.sh",
    "container-engine.sh",
    "deployment-switches.sh",
    "partition.sh",
    "resolve-region.sh",
)

_CHINA = "cn-northwest-1"
_COMMERCIAL = "us-east-1"

# Succeeds for the identity check and for the CDKToolkit lookup, returns an empty
# deployment config, and answers every other call with a benign value.
_FAKE_AWS = """#!/bin/bash
printf '%s\\n' "$*" >> "$FAKE_AWS_LOG"
case "$1 $2" in
  "sts get-caller-identity") echo 123456789012 ;;
  "cloudformation describe-stacks") echo '{}' ;;
  "ssm get-parameter") echo '{}' ;;
  "lambda get-account-settings") echo 1000 ;;
  "configure get") exit 1 ;;
  *) echo "" ;;
esac
exit 0
"""

_FAKE_ENGINE = """#!/bin/bash
printf '%s\\n' "$*" >> "$FAKE_ENGINE_LOG"
case "$1" in
  buildx) echo "default docker running v0.12 linux/amd64, linux/arm64" ;;
esac
exit 0
"""


def _write_executable(path: Path, body: str) -> None:
    path.write_text(body)
    path.chmod(0o755)


def _copy_repo(tmp_path: Path, *scripts: str) -> Path:
    """A repo copy holding the named scripts and the shared ``scripts/lib`` helpers."""
    target = tmp_path / "repo" / "scripts"
    (target / "lib").mkdir(parents=True)
    for name in scripts:
        shutil.copy(_SCRIPTS / name, target / name)
    for lib in _LIBS:
        shutil.copy(_SCRIPTS / "lib" / lib, target / "lib" / lib)
    copy_guard(target / "lib")
    return target


def _env(tmp_path: Path, bin_dir: Path, region: str, **overrides: str) -> dict[str, str]:
    # The caller's own deployment settings must not leak in.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SCL_", "AWS_", "CDK_"))}
    # The deployment is named, and the repo copy is a release checkout of a named commit
    # (deploy_fixtures.py): no script has a default for either.
    env["SCL_PREFIX"] = PREFIX
    if (tmp_path / "repo").is_dir():
        env["SCL_EXPECT_COMMIT"] = release_commit(tmp_path / "repo")
    env.update(
        {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "AWS_REGION": region,
            "FAKE_AWS_LOG": str(tmp_path / "aws.log"),
            "FAKE_ENGINE_LOG": str(tmp_path / "engine.log"),
            "CALL_LOG": str(tmp_path / "calls.log"),
            **overrides,
        }
    )
    return env


def _lines(path: Path) -> list[str]:
    return path.read_text().splitlines() if path.exists() else []


# ── preflight-deploy.sh ───────────────────────────────────────────────────


def _preflight(tmp_path: Path, region: str, **overrides: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run preflight-deploy.sh; return the result and the fake ``aws`` calls."""
    scripts = _copy_repo(tmp_path, "preflight-deploy.sh")
    for name, body in (
        ("check-tool-version.sh", 'echo "$1 ok"'),
        ("check-java-version.sh", 'echo "java ok"'),
        ("smithy-fingerprint.sh", "echo current"),
        ("check-teardown-pending.sh", 'echo "no pending teardown"'),
        ("check-vpc-limit.sh", 'echo "vpc quota ok"'),
    ):
        _write_executable(scripts / name, f"#!/bin/bash\n{body}\nexit 0\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_executable(bin_dir / "aws", _FAKE_AWS)
    _write_executable(bin_dir / "docker", _FAKE_ENGINE)
    # The registry reachability probe must not leave the host.
    _write_executable(bin_dir / "curl", '#!/bin/bash\nprintf \'%s\\n\' "$*" >> "$HOME/curl.log"\nexit 0\n')
    result = subprocess.run(
        ["bash", str(scripts / "preflight-deploy.sh"), "dev"],
        env=_env(tmp_path, bin_dir, region, CDK_DOCKER="docker", **overrides),
        capture_output=True,
        text=True,
        check=False,
    )
    return result, _lines(tmp_path / "aws.log")


_CHINA_INPUTS = {
    "SCL_LLM_BASE_URL": "https://gateway.example.com/v1",
    "SCL_LLM_API_KEY_SECRET_ARN": "arn:aws-cn:secretsmanager:cn-northwest-1:123456789012:secret:coa/gateway-AbCdEf",
    "SCL_IDP_ADMIN_EMAIL": "admin@example.com",
}


def test_china_preflight_asks_for_the_gateway_and_the_administrator(tmp_path: Path) -> None:
    result, _ = _preflight(tmp_path, _CHINA)

    assert result.returncode == 1
    assert "set SCL_LLM_BASE_URL" in result.stderr and "SCL_LLM_API_KEY_SECRET_ARN" in result.stderr
    # The administrator may also come from the deployment config, so its absence
    # here is a warning; the identity stack's blocker is the stop.
    assert "Neither SCL_IDP_ADMIN_USERNAME nor SCL_IDP_ADMIN_EMAIL is set" in result.stdout + result.stderr
    assert "initialAdminEmail" in result.stdout + result.stderr
    assert "PREFLIGHT FAILED: 1 error(s)" in result.stdout


def test_china_preflight_takes_the_administrator_by_login_name_alone(tmp_path: Path) -> None:
    """A deployment's first administrator is ``admin``: a login name, no e-mail."""
    inputs = {k: v for k, v in _CHINA_INPUTS.items() if k != "SCL_IDP_ADMIN_EMAIL"}
    result, _ = _preflight(tmp_path, _CHINA, **inputs, SCL_IDP_ADMIN_USERNAME="admin")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "signs in as admin (SCL_IDP_ADMIN_USERNAME); no e-mail given" in result.stdout


def test_china_preflight_refuses_a_login_name_in_the_e_mail_variable(tmp_path: Path) -> None:
    """``SCL_IDP_ADMIN_EMAIL=admin`` is refused here, not left to fail inside the deployment."""
    result, _ = _preflight(tmp_path, _CHINA, **{**_CHINA_INPUTS, "SCL_IDP_ADMIN_EMAIL": "admin"})

    assert result.returncode == 1
    assert "SCL_IDP_ADMIN_EMAIL is not an e-mail address (admin)" in result.stderr
    assert "SCL_IDP_ADMIN_USERNAME" in result.stderr


def test_china_preflight_refuses_a_login_name_that_is_not_one(tmp_path: Path) -> None:
    inputs = {k: v for k, v in _CHINA_INPUTS.items() if k != "SCL_IDP_ADMIN_EMAIL"}
    result, _ = _preflight(tmp_path, _CHINA, **inputs, SCL_IDP_ADMIN_USERNAME="ad min")

    assert result.returncode == 1
    assert "SCL_IDP_ADMIN_USERNAME is not a login name" in result.stderr


def test_the_login_name_reaches_the_app_as_its_context_key() -> None:
    script = (_ROOT / "scripts" / "lib" / "cdk-context.sh").read_text()
    assert '--context "idp_admin_username=$SCL_IDP_ADMIN_USERNAME"' in script
    assert '--context "idp_admin_email=$SCL_IDP_ADMIN_EMAIL"' in script


def test_china_preflight_warns_about_a_gateway_reached_without_tls(tmp_path: Path) -> None:
    """A gateway address that starts with ``http://`` is named in a warning."""
    inputs = {**_CHINA_INPUTS, "SCL_LLM_BASE_URL": "http://gateway.example.com/v1"}
    result, _ = _preflight(tmp_path, _CHINA, **inputs)

    assert "SCL_LLM_BASE_URL is http://" in result.stdout + result.stderr


def test_a_gateway_key_given_in_place_of_the_secret_arn_is_refused_and_never_printed(tmp_path: Path) -> None:
    """deploy.sh echoes its context before the app's own check runs."""
    key = "sk-not-a-real-key-0123456789"  # noqa: S105 - a made-up value that must not be echoed
    result, calls = _deploy(tmp_path, _CHINA, SCL_LLM_API_KEY_SECRET_ARN=key)

    assert result.returncode == 1
    assert "SCL_LLM_API_KEY_SECRET_ARN must be the ARN of a Secrets Manager secret" in result.stderr
    assert key not in result.stdout + result.stderr
    assert calls == []
    assert not (tmp_path / "aws.log").exists()


def test_china_preflight_checks_the_opensearch_service_linked_role(tmp_path: Path) -> None:
    result, calls = _preflight(tmp_path, _CHINA, **_CHINA_INPUTS)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "iam get-role --role-name AWSServiceRoleForAmazonOpenSearchService" in calls
    assert "OpenSearch Service service-linked role exists" in result.stdout
    assert "Model gateway configured" in result.stdout
    assert "Identity provider administrator set" in result.stdout
    # Both registries the identity provider's images come from were probed (by the fake curl).
    probes = _lines(tmp_path / "curl.log")
    assert [p.split()[-1] for p in probes] == ["https://quay.io/v2/", "https://registry-1.docker.io/v2/"]


def test_china_preflight_passes_without_touching_us_east_1_ecr_public_or_bedrock(tmp_path: Path) -> None:
    result, aws_calls = _preflight(tmp_path, _CHINA, **_CHINA_INPUTS)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Preflight passed." in result.stdout
    assert not [c for c in aws_calls if "us-east-1" in c], aws_calls
    assert not [c for c in aws_calls if c.startswith("ecr-public")], aws_calls
    assert not [c for c in aws_calls if c.startswith("bedrock")], aws_calls
    # Preflight does not read the deployment config, and looks at no VPC endpoint.
    assert not [c for c in aws_calls if c.startswith("ssm get-parameter")], aws_calls
    assert not [c for c in aws_calls if c.startswith("ec2 describe-vpc-endpoints")], aws_calls
    assert f"CDK bootstrapped in {_CHINA}" in result.stdout
    assert result.stdout.count("CDK bootstrapped in") == 1
    assert "skipped" not in result.stdout
    assert "aws-cn partition" in result.stdout
    # No container-engine login to ECR Public either.
    assert not [c for c in _lines(tmp_path / "engine.log") if c.startswith("login")]


def test_preflight_reports_an_invalid_switch_value(tmp_path: Path) -> None:
    result, _ = _preflight(tmp_path, _CHINA, **_CHINA_INPUTS, SCL_QUERY_TRACE_HISTORY="perhaps")

    assert result.returncode == 1
    assert "Invalid deployment switch value" in result.stderr
    assert "query_trace_history (SCL_QUERY_TRACE_HISTORY) must be true or false" in result.stderr
    assert "PREFLIGHT FAILED: 1 error(s)" in result.stdout


# ── deploy.sh ─────────────────────────────────────────────────────────────

# `cdk synth` leaves one template without a deploy blocker in infra/cdk.out, which
# deploy.sh inspects before it deploys (tests/unit/test_cn_deploy_blockers.py), and that
# stack's asset manifest, without an asset: deploy.sh runs from a git checkout, so the
# build contexts of the synth are looked at (tests/unit/test_cn_image_context_check.py).
_FAKE_PNPM = """#!/bin/bash
printf '%s\\n' "$*" >> "$CALL_LOG"
case " $* " in
  *" cdk synth "*) mkdir -p infra/cdk.out && echo '{"Resources":{}}' > infra/cdk.out/coa3-dev-network.template.json
    echo '{}' > infra/cdk.out/coa3-dev-network.assets.json ;;
esac
exit 0
"""


def _deploy(tmp_path: Path, region: str, **overrides: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run deploy.sh; return the result and the ordered log of stubbed calls."""
    scripts = _copy_repo(
        tmp_path, "deploy.sh", "cn_deploy_blockers.py", "cn_image_context_check.py", "cn_deploy_config.py"
    )
    _write_executable(scripts / "preflight-deploy.sh", '#!/bin/bash\necho "preflight $*" >> "$CALL_LOG"\nexit 0\n')
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_executable(bin_dir / "aws", _FAKE_AWS.replace("\"cloudformation describe-stacks\") echo '{}' ;;", ""))
    _write_executable(bin_dir / "pnpm", _FAKE_PNPM)
    result = subprocess.run(
        ["bash", str(scripts / "deploy.sh"), "dev"],
        env=_env(tmp_path, bin_dir, region, CDK_DOCKER="docker", **overrides),
        capture_output=True,
        text=True,
        check=False,
    )
    return result, _lines(tmp_path / "calls.log")


def _cdk_deploy_args(calls: list[str]) -> str:
    deploys = [c for c in calls if " cdk deploy " in f" {c} "]
    assert len(deploys) == 1, calls
    return deploys[0]


def test_china_deploy_skips_the_smus_admin_principal_check(tmp_path: Path) -> None:
    result, calls = _deploy(tmp_path, _CHINA)

    assert result.returncode == 0, result.stdout + result.stderr
    # No lookup of a role in IAM, and nothing said about one.
    assert not [c for c in _lines(tmp_path / "aws.log") if c.startswith("iam ")]
    assert "SMUS" not in result.stdout + result.stderr
    # Defaults are applied inside the CDK app: no context is forced.
    assert re.search(
        r"cdk deploy --all --context env=dev --context resource_prefix=coa3 --require-approval=never",
        _cdk_deploy_args(calls),
    )


def test_explicit_switches_reach_synth_and_deploy(tmp_path: Path) -> None:
    result, calls = _deploy(tmp_path, _CHINA, SCL_QUERY_TRACE_HISTORY=" On ")

    assert result.returncode == 0, result.stdout + result.stderr
    cdk_calls = [c for c in calls if " cdk synth " in f" {c} " or " cdk deploy " in f" {c} "]
    assert len(cdk_calls) == 2, calls
    for call in cdk_calls:
        # The resolved value, in canonical spelling.
        assert "--context query_trace_history=true" in call


def test_variables_of_removed_switches_are_neither_validated_nor_forwarded(tmp_path: Path) -> None:
    removed = {
        "SCL_LLM_PROVIDER": "gpt",
        "SCL_VECTOR_STORE": "aoss",
        "SCL_METADATA_STORE_BACKEND": "datazone",
        "SCL_EDGE_WAF": "true",
        "SCL_WEB_EXPOSURE": "cloudfront",
        "SCL_API_ENDPOINT_TYPE": "REGIONAL",
        "SCL_SELF_HOSTED_IDP": "false",
        "SCL_API_GATEWAY_CLOUDWATCH_ROLE": "true",
    }
    result, calls = _deploy(tmp_path, _CHINA, **removed)

    assert result.returncode == 0, result.stdout + result.stderr
    assert re.search(
        r"cdk deploy --all --context env=dev --context resource_prefix=coa3 --require-approval=never",
        _cdk_deploy_args(calls),
    )


def test_deploy_stops_on_an_invalid_switch_before_any_build(tmp_path: Path) -> None:
    result, calls = _deploy(tmp_path, _CHINA, SCL_QUERY_TRACE_HISTORY="perhaps")

    assert result.returncode == 1
    assert "query_trace_history (SCL_QUERY_TRACE_HISTORY) must be true or false" in result.stderr
    assert calls == []


# ── destroy.sh, deploy-serve.sh: shared helpers, no private region tests ──


def test_destroy_derives_its_partition_and_switch_context_from_the_shared_helpers() -> None:
    text = (_SCRIPTS / "destroy.sh").read_text()

    assert 'source "${REPO_ROOT}/scripts/lib/deployment-switches.sh"' in text
    assert 'GLUE_PARTITION="$(coa_partition "$REGION")"' in text
    assert "coa_switch_context_pairs" in text


def test_destroy_context_carries_explicit_switches(tmp_path: Path) -> None:
    """The lines that build destroy.sh's CDK context, run on their own."""
    text = (_SCRIPTS / "destroy.sh").read_text()
    start = text.index('CONTEXT="--context env=$ENV --context resource_prefix=$PREFIX"')
    end = text.index("# Statuses that mean", start)
    harness = (
        "set -euo pipefail\n"
        f'source "{_SCRIPTS / "lib" / "deployment-switches.sh"}"\n'
        "ENV=dev\nPREFIX=coa3\n" + text[start:end] + '\nprintf "%s\\n" "$CONTEXT"\n'
    )

    def run(**env: str) -> str:
        base = {k: v for k, v in os.environ.items() if not k.startswith("SCL_")}
        return subprocess.run(
            ["bash", "-c", harness], env={**base, **env}, capture_output=True, text=True, check=True
        ).stdout.strip()

    # Stand-ins for what the app does not synthesize without: the model gateway and the addresses.
    stand_ins = (
        " --context llm_base_url=https://not-needed-for-destroy.invalid/v1 --context llm_api_key_secret_arn="
        "arn:aws-cn:secretsmanager:cn-northwest-1:000000000000:secret:not-needed-for-destroy"
        " --context entry_eip_allocation_id=eipalloc-00000000 --context entry_ip_address=192.0.2.1"
        " --context launchpad_origin=https://192.0.2.2:8443"
    )
    names = "--context env=dev --context resource_prefix=coa3"
    assert run(REGION=_CHINA) == names + stand_ins
    assert run(REGION=_CHINA, SCL_QUERY_TRACE_HISTORY="true") == (
        names + stand_ins + " --context query_trace_history=true"
    )
    # A variable no switch reads adds nothing.
    assert run(REGION=_CHINA, SCL_EDGE_WAF="false", SCL_VECTOR_STORE="opensearch") == names + stand_ins


def test_destroy_can_synthesize_an_openai_compatible_deployment_without_its_gateway_settings(tmp_path: Path) -> None:
    """Destroy lists stacks from a synth; the app requires the gateway there, so destroy supplies stand-ins."""
    text = (_SCRIPTS / "destroy.sh").read_text()
    start = text.index('CONTEXT="--context env=$ENV --context resource_prefix=$PREFIX"')
    end = text.index("# Statuses that mean", start)
    harness = (
        "set -euo pipefail\n"
        f'source "{_SCRIPTS / "lib" / "deployment-switches.sh"}"\n'
        "ENV=dev\nPREFIX=coa3\n" + text[start:end] + '\nprintf "%s\\n" "$CONTEXT"\n'
    )

    def run(**env: str) -> str:
        base = {k: v for k, v in os.environ.items() if not k.startswith("SCL_")}
        return subprocess.run(
            ["bash", "-c", harness], env={**base, **env}, capture_output=True, text=True, check=True
        ).stdout.strip()

    stand_ins = run(REGION=_CHINA)
    assert "--context llm_base_url=https://not-needed-for-destroy.invalid/v1" in stand_ins
    stand_in_arn = "arn:aws-cn:secretsmanager:cn-northwest-1:000000000000:secret:not-needed-for-destroy"
    assert f"--context llm_api_key_secret_arn={stand_in_arn}" in stand_ins
    real_arn = "arn:aws-cn:secretsmanager:cn-northwest-1:123456789012:secret:coa/gateway-AbCdEf"
    real = run(REGION=_CHINA, SCL_LLM_BASE_URL="https://gateway.example.com/v1", SCL_LLM_API_KEY_SECRET_ARN=real_arn)
    assert "--context llm_base_url=https://gateway.example.com/v1" in real
    assert f"--context llm_api_key_secret_arn={real_arn}" in real
    assert "not-needed-for-destroy" not in real
    # The stand-in ARN is spelled for the region's partition.
    commercial = "arn:aws:secretsmanager:us-east-1:000000000000:secret:not-needed-for-destroy"
    assert f"--context llm_api_key_secret_arn={commercial}" in run(REGION=_COMMERCIAL)


def test_destroy_can_synthesize_the_identity_stack_without_the_addresses_at_hand(tmp_path: Path) -> None:
    """The app refuses to synthesize the identity stack without the three addresses it is handed
    (platform/addresses); destroy lists stacks from a synth, so it passes them, or stand-ins."""
    text = (_SCRIPTS / "destroy.sh").read_text()
    start = text.index('CONTEXT="--context env=$ENV --context resource_prefix=$PREFIX"')
    end = text.index("# Statuses that mean", start)
    harness = (
        "set -euo pipefail\n"
        f'source "{_SCRIPTS / "lib" / "deployment-switches.sh"}"\n'
        "ENV=dev\nPREFIX=coa3\n" + text[start:end] + '\nprintf "%s\\n" "$CONTEXT"\n'
    )

    def run(**env: str) -> list[str]:
        base = {k: v for k, v in os.environ.items() if not k.startswith("SCL_")}
        words = subprocess.run(
            ["bash", "-c", harness], env={**base, **env}, capture_output=True, text=True, check=True
        ).stdout.split()
        return [word for word in words if word.startswith(("entry_", "launchpad_"))]

    # Stand-ins from the documentation range, in the shapes the app accepts, the two origins apart.
    assert run(REGION=_CHINA) == [
        "entry_eip_allocation_id=eipalloc-00000000",
        "entry_ip_address=192.0.2.1",
        "launchpad_origin=https://192.0.2.2:8443",
    ]
    # The real values when they are at hand, each on its own.
    assert run(
        REGION=_CHINA,
        SCL_ENTRY_EIP_ALLOCATION_ID="eipalloc-0abc",
        SCL_ENTRY_IP_ADDRESS="203.0.113.10",
        SCL_LAUNCHPAD_ORIGIN="https://203.0.113.20:8443",
    ) == [
        "entry_eip_allocation_id=eipalloc-0abc",
        "entry_ip_address=203.0.113.10",
        "launchpad_origin=https://203.0.113.20:8443",
    ]
    assert run(REGION=_CHINA, SCL_LAUNCHPAD_ORIGIN="https://203.0.113.20:9443") == [
        "entry_eip_allocation_id=eipalloc-00000000",
        "entry_ip_address=192.0.2.1",
        "launchpad_origin=https://203.0.113.20:9443",
    ]


def test_destroy_makes_no_datazone_or_smus_call_when_the_catalog_is_a_table() -> None:
    """The catalog is a DynamoDB table that goes with its stack: no step looks for a domain."""
    text = (_SCRIPTS / "destroy.sh").read_text()

    assert "datazone" not in text.lower()
    assert "smus" not in text.lower()


def test_deploy_serve_builds_registry_and_agentcore_hosts_from_the_partition_helper() -> None:
    text = (_SCRIPTS / "deploy-serve.sh").read_text()

    assert 'ECR_REGISTRY="$(coa_ecr_registry "${ACCOUNT}" "${REGION}")"' in text
    assert "coa_agentcore_endpoint" in text
    assert ".amazonaws.com" not in text


@pytest.mark.parametrize(
    ("region", "registry", "agentcore"),
    [
        (
            "us-east-1",
            "123456789012.dkr.ecr.us-east-1.amazonaws.com",
            "https://bedrock-agentcore.us-east-1.amazonaws.com",
        ),
        (
            "cn-northwest-1",
            "123456789012.dkr.ecr.cn-northwest-1.amazonaws.com.cn",
            "https://bedrock-agentcore.cn-northwest-1.amazonaws.com.cn",
        ),
    ],
)
def test_partition_helper_hosts(region: str, registry: str, agentcore: str) -> None:
    out = subprocess.run(
        [
            "bash",
            "-c",
            f'set -euo pipefail; source "{_SCRIPTS / "lib" / "partition.sh"}"; '
            f"coa_ecr_registry 123456789012 {region}; coa_agentcore_endpoint {region}",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()

    assert out == [registry, agentcore]


def test_no_script_tests_the_region_for_a_partition_outside_the_shared_helpers() -> None:
    """A `cn-*)` case arm or a `cn-` prefix test anywhere else is a second source of truth."""
    allowed = {"scripts/lib/partition.sh"}
    pattern = re.compile(r"cn-\*\)|== ?\"?cn-|\bcn-\*")
    offenders = sorted(
        str(path.relative_to(_ROOT))
        for path in _SCRIPTS.rglob("*.sh")
        if str(path.relative_to(_ROOT)) not in allowed and pattern.search(path.read_text())
    )

    assert not offenders, f"take the partition from scripts/lib/partition.sh: {offenders}"


def test_china_preflight_does_not_probe_a_registry_whose_image_is_taken_from_elsewhere(tmp_path: Path) -> None:
    """docker.io does not answer from inside China; the JWKS proxy's base image is then named explicitly."""
    result, _ = _preflight(
        tmp_path,
        _CHINA,
        **_CHINA_INPUTS,
        SCL_IMAGE_NGINX_IMAGE="public.ecr.aws/nginx/nginx-unprivileged:1.28-alpine@sha256:7377697a821c131a924a7105fafbe7414db4e9fcc77a6f08f776f33f141ec3f8",
    )

    probes = [line.split()[-1] for line in _lines(tmp_path / "curl.log")]
    assert probes == ["https://quay.io/v2/"]
    assert "The JWKS proxy's base image comes from SCL_IMAGE_NGINX_IMAGE" in result.stdout


def test_china_preflight_with_an_external_identity_provider_asks_for_no_administrator(tmp_path: Path) -> None:
    """Nothing of an identity provider is deployed: no first account to name, no image of it to reach."""
    inputs = {k: v for k, v in _CHINA_INPUTS.items() if k != "SCL_IDP_ADMIN_EMAIL"}
    result, _ = _preflight(tmp_path, _CHINA, **inputs, SCL_IDENTITY_PROVIDER="external")
    said = result.stdout + result.stderr

    assert result.returncode == 0, said
    assert "Identity provider: external (SCL_IDENTITY_PROVIDER)" in result.stdout
    assert "cn_deploy_config.py --external-provider" in result.stdout
    for line in ("SCL_IDP_ADMIN_USERNAME nor SCL_IDP_ADMIN_EMAIL", "Identity provider administrator set", "quay.io"):
        assert line not in said
    assert "name nobody here" not in said


def test_an_administrator_named_for_an_external_identity_provider_names_nobody(tmp_path: Path) -> None:
    named, _ = _preflight(tmp_path, _CHINA, **_CHINA_INPUTS, SCL_IDENTITY_PROVIDER="external")
    assert named.returncode == 0
    assert "name nobody here" in named.stdout + named.stderr


def test_china_preflight_refuses_a_misspelt_identity_provider(tmp_path: Path) -> None:
    result, _ = _preflight(tmp_path, _CHINA, **_CHINA_INPUTS, SCL_IDENTITY_PROVIDER="External")

    assert result.returncode == 1
    assert "SCL_IDENTITY_PROVIDER must be 'bundled' or 'external' (got 'External')" in result.stderr


def test_china_preflight_without_the_variable_checks_the_bundled_provider(tmp_path: Path) -> None:
    default, _ = _preflight(tmp_path, _CHINA, **_CHINA_INPUTS)
    assert default.returncode == 0, default.stdout + default.stderr
    assert "Identity provider administrator set (SCL_IDP_ADMIN_EMAIL)" in default.stdout
    assert "Identity provider: external" not in default.stdout


def test_the_identity_provider_reaches_the_app_as_its_context_key() -> None:
    script = (_ROOT / "scripts" / "lib" / "cdk-context.sh").read_text()
    assert '[ -n "${SCL_IDENTITY_PROVIDER:-}" ] && CONTEXT+=(--context "identity_provider=$SCL_IDENTITY_PROVIDER")' in (
        script
    )
