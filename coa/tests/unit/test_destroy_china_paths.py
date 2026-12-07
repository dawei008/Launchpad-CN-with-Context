# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""destroy.sh: the parts a China-partition teardown depends on.

- The Athena managed connector leaves a detached network interface behind when its Glue
  connection is deleted (description ``<12 hex>-POSTGRESQL``, interface type
  ``lambda``, still holding the connection's security group 45 minutes later). The stock
  ``glue_enis_released`` deletes it by security group before the groups and the network
  stack go; these tests pin that it matches the observed shape and nothing else.
- A deployment leaves the secrets of users added later; ``report_identity_leftovers`` names
  them and only removes them when asked. The entry's Elastic IP is not the deployment's: it
  belongs to the addresses stack (``platform/addresses``), and destroy never looks for,
  reports or releases an address.

Functions are cut out of the script and run with a fake ``aws``. Nothing reaches AWS.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from deploy_fixtures import PREFIX, copy_guard

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_DESTROY = _ROOT / "scripts" / "destroy.sh"
_SWITCHES = _ROOT / "scripts" / "lib" / "deployment-switches.sh"


def _function(name: str) -> str:
    """The text of one top-level shell function of destroy.sh."""
    text = _DESTROY.read_text()
    start = text.index(f"\n{name}() {{\n") + 1
    end = text.index("\n}\n", start) + 3
    return text[start:end]


def _run(tmp_path: Path, script: str, fake_aws: str, **env: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    log = tmp_path / "aws.log"
    log.write_text("")
    aws = bin_dir / "aws"
    aws.write_text('#!/bin/bash\nprintf \'%s\\n\' "$*" >> "$FAKE_AWS_LOG"\n' + fake_aws + "\nexit 0\n")
    aws.chmod(0o755)
    harness = (
        "set -uo pipefail\n"
        f'source "{_SWITCHES}"\n'
        'ok() { echo "OK: $1"; }; info() { echo "INFO: $1"; }; warn() { echo "WARN: $1"; }; err() { echo "ERR: $1"; }\n'
        + script
    )
    base = {k: v for k, v in os.environ.items() if not k.startswith(("SCL_", "AWS_"))}
    result = subprocess.run(
        ["bash", "-c", harness],
        env={**base, "PATH": f"{bin_dir}:{base['PATH']}", "FAKE_AWS_LOG": str(log), **env},
        capture_output=True,
        text=True,
        check=False,
    )
    return result, log.read_text().splitlines()


# ── the managed connector's leftover network interface ─────────────────────

_ENIS = (
    # id, status, vpc, description
    "eni-0aaa\tavailable\tvpc-own\tcb5bf3684154-POSTGRESQL\n"  # detached, Glue's
    "eni-0bbb\tin-use\tvpc-own\t0123456789ab-MYSQL\n"  # still attached: AWS's to release
    "eni-0ccc\tavailable\tvpc-own\tAWS Lambda VPC ENI-coa-dev-something\n"  # not Glue's
    "eni-0ddd\tavailable\tvpc-other\tcb5bf3684154-POSTGRESQL\n"  # another VPC
)


def _glue_enis(tmp_path: Path, describe_output: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    fake = f"case \"$1 $2\" in\n  \"ec2 describe-network-interfaces\") printf '%s' '{describe_output}' ;;\nesac"
    script = (
        "REGION=cn-northwest-1\nCONNECTOR_SG_ID=sg-connector\nVPC_ID=vpc-own\n"
        + _function("glue_enis_released")
        + '\nglue_enis_released; echo "rc=$? held=[$GLUE_HELD_ENIS]"\n'
    )
    return _run(tmp_path, script, fake)


def test_the_detached_connector_interface_is_found_by_security_group_and_deleted(tmp_path: Path) -> None:
    result, calls = _glue_enis(tmp_path, _ENIS)

    lookups = [c for c in calls if c.startswith("ec2 describe-network-interfaces")]
    assert len(lookups) == 1
    assert "--filters Name=group-id,Values=sg-connector" in lookups[0]
    deletes = [c for c in calls if c.startswith("ec2 delete-network-interface")]
    # Only the detached interface of this deployment's VPC whose description is Glue's.
    assert deletes == ["ec2 delete-network-interface --network-interface-id eni-0aaa --region cn-northwest-1"]
    assert "Deleted ENI eni-0aaa (cb5bf3684154-POSTGRESQL)" in result.stdout
    # The attached one and the one in another VPC are still held: the network stack must wait.
    assert "rc=1 held=[eni-0bbb eni-0ddd]" in result.stdout


def test_nothing_is_held_once_only_the_detached_interface_was_left(tmp_path: Path) -> None:
    result, calls = _glue_enis(tmp_path, "eni-0aaa\tavailable\tvpc-own\tcb5bf3684154-POSTGRESQL\n")

    assert "rc=0 held=[]" in result.stdout
    assert any(c.startswith("ec2 delete-network-interface --network-interface-id eni-0aaa") for c in calls)


def test_the_interfaces_are_released_before_the_security_groups_and_the_network_stack() -> None:
    text = _DESTROY.read_text()
    step_eight = text[text.index('echo "=== Step 7/7: Finish the network stack ==="') :]
    order = [
        step_eight.index(f"\n  {call}\n")
        for call in ("wait_for_glue_enis", "sweep_runtime_sgs", "finish_network_stack")
    ]
    assert order == sorted(order)
    # And step 7 comes after every other stack is destroyed (step 6).
    assert text.index("=== Step 6/7: cdk destroy (every stack but network) ===") < text.index(
        "=== Step 7/7: Finish the network stack ==="
    )


def test_the_guardduty_sweep_only_targets_the_runtime_monitoring_data_endpoint() -> None:
    """Ningxia lists `guardduty` but not `guardduty-data`: nothing to sweep there, and the
    control-plane endpoint (which may be a customer's own, in an imported VPC) is never matched."""
    text = _DESTROY.read_text()
    assert 'GUARDDUTY_SERVICE="com.amazonaws.${REGION}.guardduty-data"' in text
    assert '.guardduty"' not in text


# ── what a self-hosted identity provider leaves behind ─────────────────────

_FAKE_IDENTITY_AWS = """case "$1 $2" in
  "secretsmanager list-secrets")
    case "$*" in
      *"Values=coa-dev-idp/users/"*) printf 'coa-dev-idp/users/analyst@example.com\\n' ;;
      *"Values=coa-dev-idp/login/"*)
        case "${FAKE_LOGIN:-one}" in
          one) printf 'coa-dev-idp/login/launchpad-web\\n' ;;
          none) printf 'None\\n' ;;
          denied) echo "An error occurred (AccessDeniedException)" >&2; exit 254 ;;
        esac ;;
    esac ;;
  "ssm get-parameter")
    case "${FAKE_CONFIG:-oidc}" in
      oidc) echo '{"oidcSettings":{"issuerUrl":"https://203.0.113.10:8443/idp/realms/coa"}}' ;;
      plain) echo '{"bedrockLlmModelId":"m"}' ;;
      none) echo "An error occurred (ParameterNotFound) when calling the GetParameter operation" >&2; exit 254 ;;
      denied) echo "An error occurred (AccessDeniedException)" >&2; exit 254 ;;
    esac ;;
esac"""


def _leftovers(tmp_path: Path, region: str, **env: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    script = (
        f"REGION={region}\nPREFIX=coa\nENV=dev\nSTACK_PREFIX=coa-dev\n"
        + _function("report_idp_secrets")
        + "\n"
        + _function("report_identity_leftovers")
        + "\nreport_identity_leftovers\n"
    )
    return _run(tmp_path, script, _FAKE_IDENTITY_AWS, **env)


def test_the_user_secrets_are_named_and_kept_by_default(tmp_path: Path) -> None:
    result, calls = _leftovers(tmp_path, "cn-northwest-1")

    assert result.returncode == 0, result.stderr
    assert "Kept: identity-provider user secret coa-dev-idp/users/analyst@example.com" in result.stdout
    assert any("list-secrets" in c and "Key=name,Values=coa-dev-idp/users/" in c for c in calls)
    assert not any(c.startswith("secretsmanager delete-secret") for c in calls)


def test_they_are_removed_only_when_asked(tmp_path: Path) -> None:
    result, calls = _leftovers(tmp_path, "cn-northwest-1", SCL_DESTROY_DELETE_IDP_USER_SECRETS="true")

    assert result.returncode == 0, result.stderr
    assert any(
        c.startswith("secretsmanager delete-secret") and "coa-dev-idp/users/analyst@example.com" in c for c in calls
    )


def _dir(parent: Path, name: str) -> Path:
    made = parent / name
    made.mkdir()
    return made


def test_the_login_client_credentials_are_named_and_kept_by_default(tmp_path: Path) -> None:
    """<prefix>-<env>-idp/login/* is written by the initializer, owned by no stack, and holds a
    client secret. The teardown names it and keeps it unless asked."""
    result, calls = _leftovers(tmp_path, "cn-northwest-1")

    assert result.returncode == 0, result.stderr
    assert (
        "Kept: identity-provider login-client secret coa-dev-idp/login/launchpad-web. Delete it with:" in result.stdout
    )
    assert (
        "aws secretsmanager delete-secret --region cn-northwest-1 --secret-id coa-dev-idp/login/launchpad-web"
        in result.stdout
    )
    assert any("list-secrets" in c and "Key=name,Values=coa-dev-idp/login/" in c for c in calls)
    assert not any(c.startswith("secretsmanager delete-secret") for c in calls)


def test_the_login_client_credentials_are_removed_only_by_their_own_variable(tmp_path: Path) -> None:
    # The users' variable does not reach them …
    _, calls = _leftovers(_dir(tmp_path, "users"), "cn-northwest-1", SCL_DESTROY_DELETE_IDP_USER_SECRETS="true")
    deleted = [c for c in calls if c.startswith("secretsmanager delete-secret")]
    assert len(deleted) == 1 and "coa-dev-idp/users/analyst@example.com" in deleted[0]
    # … and theirs does not reach the users' secrets.
    result, calls = _leftovers(_dir(tmp_path, "login"), "cn-northwest-1", SCL_DESTROY_DELETE_IDP_LOGIN_SECRETS="true")
    assert result.returncode == 0, result.stderr
    deleted = [c for c in calls if c.startswith("secretsmanager delete-secret")]
    assert len(deleted) == 1 and "coa-dev-idp/login/launchpad-web" in deleted[0]
    assert "--force-delete-without-recovery" in deleted[0]
    assert "Kept: identity-provider user secret coa-dev-idp/users/analyst@example.com" in result.stdout


def test_no_login_client_and_an_unreadable_list_are_told_apart(tmp_path: Path) -> None:
    result, _ = _leftovers(_dir(tmp_path, "none"), "cn-northwest-1", FAKE_LOGIN="none")
    assert result.returncode == 0, result.stderr
    assert "login-client" not in result.stdout + result.stderr
    result, _ = _leftovers(_dir(tmp_path, "denied"), "cn-northwest-1", FAKE_LOGIN="denied")
    assert result.returncode == 0, result.stderr
    assert "Could not look for identity-provider login-client secrets (coa-dev-idp/login/)" in (
        result.stdout + result.stderr
    )


def test_destroy_never_looks_for_or_releases_an_address(tmp_path: Path) -> None:
    """The entry's Elastic IP is the addresses stack's (platform/addresses) and outlives this deployment:
    it is said to be kept, with no AWS call, and no option releases it."""
    result, calls = _leftovers(
        tmp_path,
        "cn-northwest-1",
        SCL_DESTROY_RELEASE_ENTRY_EIP="true",
        SCL_DESTROY_DELETE_IDP_USER_SECRETS="true",
    )

    assert result.returncode == 0, result.stderr
    assert not any(c.startswith("ec2 ") for c in calls), calls
    assert "Kept: the entry's and the Launchpad console's Elastic IPs." in result.stdout
    assert "platform/addresses" in result.stdout
    assert "SCL_ENTRY_EIP_ALLOCATION_ID, SCL_ENTRY_IP_ADDRESS and SCL_LAUNCHPAD_ORIGIN" in result.stdout
    # Nowhere in the script: no address is looked up by a tag, none is released.
    text = _DESTROY.read_text()
    for stale in ("release-address", "describe-addresses", "SCL_DESTROY_RELEASE_ENTRY_EIP", '-entry"'):
        assert stale not in text, stale


def test_the_deployment_config_that_outlives_the_stacks_is_announced_loudly(tmp_path: Path) -> None:
    """/<prefix>/config belongs to no stack and still names the destroyed entry's issuer."""
    result, calls = _leftovers(tmp_path, "cn-northwest-1")

    assert result.returncode == 0, result.stderr
    assert "WARNING: SSM parameter /coa/config REMAINS" in result.stdout
    assert "https://203.0.113.10:8443/idp/realms/coa" in result.stdout
    assert "scripts/cn_deploy_config.py --env dev --models <file> --write" in result.stdout
    assert any(c.startswith("ssm get-parameter") and "--name /coa/config" in c for c in calls)
    # Named, never removed or rewritten: it also holds settings destroy does not own.
    assert not any(c.startswith(("ssm delete-parameter", "ssm put-parameter")) for c in calls)


def test_a_config_without_oidc_settings_or_no_config_is_not_announced(tmp_path: Path) -> None:
    for state in ("plain", "none"):
        (tmp_path / state).mkdir()
        result, _ = _leftovers(tmp_path / state, "cn-northwest-1", FAKE_CONFIG=state)
        assert result.returncode == 0, result.stderr
        assert "/coa/config" not in result.stdout


def test_a_config_that_cannot_be_read_is_reported(tmp_path: Path) -> None:
    result, _ = _leftovers(tmp_path, "cn-northwest-1", FAKE_CONFIG="denied")

    assert result.returncode == 0, result.stderr
    assert "Could not read SSM parameter /coa/config" in result.stdout + result.stderr


def test_destroy_reports_the_leftovers_after_the_stacks_are_gone() -> None:
    text = _DESTROY.read_text()
    assert (
        'echo "All $STACK_PREFIX stacks deleted."\n'
        "report_identity_leftovers\nreport_query_trace_table\nreport_unowned_leftovers\n"
        "report_retained_resources\nexit 0" in text
    )


# ── the query trace table outlives the serve stack ─────────────────────────
# It is retained and deletion-protected (it holds what users asked). Destroy leaves it and
# must say so: unsaid, the next deployment with the history on is refused by the guard.

_FAKE_TRACE_AWS = """case "$1 $2" in
  "dynamodb describe-table")
    case "${FAKE_TABLE:-kept}" in
      kept) echo ACTIVE ;;
      none) echo "An error occurred (ResourceNotFoundException) when calling the DescribeTable operation" >&2
        exit 254 ;;
      denied) echo "An error occurred (AccessDeniedException)" >&2; exit 254 ;;
    esac ;;
esac"""


def _trace_table(tmp_path: Path, region: str, **env: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    script = (
        f"REGION={region}\nPREFIX=coa3\nENV=v3\nSTACK_PREFIX=coa3-v3\n"
        + _function("report_query_trace_table")
        + "\nreport_query_trace_table\n"
    )
    return _run(tmp_path, script, _FAKE_TRACE_AWS, **env)


@pytest.mark.parametrize("region", ["cn-northwest-1", "us-east-1"])
def test_a_kept_query_trace_table_is_named_with_how_to_remove_it_and_never_deleted(tmp_path: Path, region: str) -> None:
    result, calls = _trace_table(tmp_path, region)

    assert result.returncode == 0, result.stderr
    assert "Kept: the query trace table coa3-v3-query-traces and its records" in result.stdout
    assert "SCL_QUERY_TRACE_HISTORY=true is refused" in result.stdout
    assert (
        f"aws dynamodb update-table --region {region} --table-name coa3-v3-query-traces "
        "--no-deletion-protection-enabled"
    ) in result.stdout
    assert f"aws dynamodb delete-table --region {region} --table-name coa3-v3-query-traces" in result.stdout
    # One read of this deployment's table; the commands are printed, not run.
    assert len(calls) == 1
    assert calls[0].startswith("dynamodb describe-table") and "--table-name coa3-v3-query-traces" in calls[0]


def test_a_deployment_without_a_query_trace_table_gets_no_line(tmp_path: Path) -> None:
    result, calls = _trace_table(tmp_path, "cn-northwest-1", FAKE_TABLE="none")

    assert result.returncode == 0, result.stderr
    assert result.stdout == "" and result.stderr == ""
    assert len(calls) == 1


def test_a_query_trace_table_that_cannot_be_looked_for_is_reported(tmp_path: Path) -> None:
    result, _ = _trace_table(tmp_path, "cn-northwest-1", FAKE_TABLE="denied")

    assert result.returncode == 0
    assert "Could not look for the query trace table coa3-v3-query-traces" in result.stdout + result.stderr
    assert "Kept:" not in result.stdout


def test_the_table_destroy_names_is_the_one_the_deploy_guard_looks_for() -> None:
    guard = (_DESTROY.parent / "lib" / "deployment-switches.sh").read_text()
    assert 'local table="${prefix}-${env_name}-query-traces"' in guard
    assert 'local table="${STACK_PREFIX}-query-traces"' in _DESTROY.read_text()


def test_destroy_never_prints_a_key_pasted_in_place_of_the_secret_arn(tmp_path: Path) -> None:
    """Destroy.sh echoes its CDK context."""
    key = "sk-not-a-real-key-0123456789"  # noqa: S105 - a made-up value that must not be echoed
    scripts = tmp_path / "repo" / "scripts"
    (scripts / "lib").mkdir(parents=True)
    shutil.copy(_DESTROY, scripts / "destroy.sh")
    for lib in _DESTROY.parent.joinpath("lib").glob("*.sh"):
        shutil.copy(lib, scripts / "lib" / lib.name)
    copy_guard(scripts / "lib")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "aws").write_text('#!/bin/bash\nprintf \'%s\\n\' "$*" >> "$FAKE_AWS_LOG"\necho 123456789012\n')
    (bin_dir / "aws").chmod(0o755)
    base = {k: v for k, v in os.environ.items() if not k.startswith(("SCL_", "AWS_", "CDK_"))}
    result = subprocess.run(
        ["bash", str(scripts / "destroy.sh"), "dev"],
        env={
            **base,
            "PATH": f"{bin_dir}:{base['PATH']}",
            "HOME": str(tmp_path),
            "AWS_REGION": "cn-northwest-1",
            "FAKE_AWS_LOG": str(tmp_path / "aws.log"),
            "SCL_LLM_API_KEY_SECRET_ARN": key,
            "SCL_PREFIX": PREFIX,
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1
    assert "SCL_LLM_API_KEY_SECRET_ARN must be the ARN of a Secrets Manager secret" in result.stderr
    assert key not in result.stdout + result.stderr
