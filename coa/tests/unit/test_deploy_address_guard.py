# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""``deploy.sh`` never moves the identity stack to other addresses, and hands the app all three.

The identity stack allocates no address. The entry's Elastic IP and the Launchpad console's
origin come from the addresses stack (``platform/addresses``) as ``SCL_ENTRY_EIP_ALLOCATION_ID``,
``SCL_ENTRY_IP_ADDRESS`` and ``SCL_LAUNCHPAD_ORIGIN``; ``scripts/lib/cdk-context.sh`` forwards
them as CDK context and the app refuses to synthesize without them. A deploy that is given
other values than the deployed identity stack has would move the entry without any error at
synth or deploy. Every phase therefore compares them with the stack's outputs first
(``cn_deploy_config.py --check-addresses`` in phase 1, ``--check`` otherwise) and refuses a
difference before anything is installed, built, synthesized or deployed.

A fake ``aws`` answers the one stack read, a fake ``pnpm`` stands in for the CDK CLI. Nothing
reaches AWS.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

# The harness of the sibling test (this directory is not a package).
_spec = importlib.util.spec_from_file_location(
    "_deploy_partition_harness", Path(__file__).with_name("test_deploy_partition_switches.py")
)
assert _spec is not None and _spec.loader is not None
_harness = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_harness)
_CHINA = _harness._CHINA

# ... and the one that records each `cdk` call's arguments one by one.
_spec = importlib.util.spec_from_file_location(
    "_deploy_context_harness", Path(__file__).with_name("test_deploy_graph_sources_context.py")
)
assert _spec is not None and _spec.loader is not None
_argv_harness = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_argv_harness)

# What the addresses stack hands every deploy of this environment (documentation addresses).
_GIVEN = {
    "SCL_ENTRY_EIP_ALLOCATION_ID": "eipalloc-0abc",
    "SCL_ENTRY_IP_ADDRESS": "203.0.113.10",
    "SCL_LAUNCHPAD_ORIGIN": "https://203.0.113.20:8443",
}
# ... and what the identity stack publishes back once it is deployed with them.
_OUTPUTS = {
    "IssuerUrl": "https://203.0.113.10:8443/idp/realms/platform",
    "InternalJwksUri": "http://idp.coa3-dev-services.local:8081/idp/realms/platform/protocol/openid-connect/certs",
    "EntryIpAddress": "203.0.113.10",
    "EntryAllocationId": "eipalloc-0abc",
    "LaunchpadOrigin": "https://203.0.113.20:8443",
}
_OTHER = {
    "SCL_ENTRY_EIP_ALLOCATION_ID": "eipalloc-0other",
    "SCL_ENTRY_IP_ADDRESS": "198.51.100.7",
    "SCL_LAUNCHPAD_ORIGIN": "https://198.51.100.8:8443",
}

# The identity stack's outputs from a file; no file, no stack; FAKE_DENIED, no permission.
_FAKE_AWS = """#!/bin/bash
printf '%s\\n' "$*" >> "$FAKE_AWS_LOG"
case "$1 $2" in
  "sts get-caller-identity") echo 123456789012 ;;
  "cloudformation describe-stacks")
    case " $* " in
      *" --stack-name coa3-dev-identity "*)
        if [ -n "${FAKE_DENIED:-}" ]; then echo "An error occurred (AccessDenied)" >&2; exit 254; fi
        if [ -f "$FAKE_OUTPUTS" ]; then cat "$FAKE_OUTPUTS"; else
          echo "An error occurred (ValidationError): Stack with id coa3-dev-identity does not exist" >&2
          exit 254
        fi ;;
      *) echo "" ;;
    esac ;;
  "ssm get-parameter") echo '{}' ;;
  "configure get") exit 1 ;;
  *) echo "" ;;
esac
exit 0
"""

# `cdk synth` leaves the three phase-1 templates, none with a deploy blocker.
_FAKE_PNPM = """#!/bin/bash
printf '%s\\n' "$*" >> "$CALL_LOG"
case " $* " in
  *" cdk synth "*) mkdir -p infra/cdk.out
    for stack in network eni-warm identity; do
      echo '{"Resources":{}}' > "infra/cdk.out/coa3-dev-$stack.template.json"
      echo '{}' > "infra/cdk.out/coa3-dev-$stack.assets.json"
    done ;;
esac
exit 0
"""

_WRITES = ("create", "update", "delete", "put", "release", "associate", "disassociate", "deploy", "execute")


def _deploy(
    tmp_path: Path,
    region: str,
    *args: str,
    deployed: dict[str, str] | None = None,
    **overrides: str,
) -> tuple[subprocess.CompletedProcess[str], list[str], list[str]]:
    """Run ``deploy.sh dev <args>``; return the result, the stubbed ``pnpm`` calls and the ``aws`` calls."""
    scripts = _harness._copy_repo(
        tmp_path, "deploy.sh", "cn_deploy_blockers.py", "cn_image_context_check.py", "cn_deploy_config.py"
    )
    _harness._write_executable(scripts / "check-smus-admin-principal.sh", "#!/bin/bash\nexit 0\n")
    _harness._write_executable(scripts / "preflight-deploy.sh", "#!/bin/bash\nexit 0\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _harness._write_executable(bin_dir / "aws", _FAKE_AWS)
    _harness._write_executable(bin_dir / "pnpm", _FAKE_PNPM)
    outputs = tmp_path / "identity-outputs.json"
    if deployed is not None:
        outputs.write_text(json.dumps([{"OutputKey": k, "OutputValue": v} for k, v in deployed.items()]))
    result = subprocess.run(
        ["bash", str(scripts / "deploy.sh"), "dev", *args],
        env=_harness._env(tmp_path, bin_dir, region, CDK_DOCKER="docker", FAKE_OUTPUTS=str(outputs), **overrides),
        capture_output=True,
        text=True,
        check=False,
    )
    return result, _harness._lines(tmp_path / "calls.log"), _harness._lines(tmp_path / "aws.log")


def _cdk(calls: list[str], command: str) -> str:
    (call,) = [c for c in calls if f" cdk {command} " in f" {c} "]
    return call


def _no_write(aws_calls: list[str]) -> bool:
    return not [c for c in aws_calls if any(c.split()[1].startswith(verb) for verb in _WRITES)]


# ── the three values reach the app ───────────────────────────────────────────


def test_the_three_addresses_reach_synth_and_deploy_as_context(tmp_path: Path) -> None:
    result, calls, _ = _deploy(tmp_path, _CHINA, "--phase", "1", deployed=_OUTPUTS, **_GIVEN)

    assert result.returncode == 0, result.stdout + result.stderr
    for command in ("synth", "deploy"):
        call = _cdk(calls, command)
        assert "--context entry_eip_allocation_id=eipalloc-0abc" in call
        assert "--context entry_ip_address=203.0.113.10" in call
        assert "--context launchpad_origin=https://203.0.113.20:8443" in call
    # Phase 1 and nothing else.
    assert "coa3-dev-network coa3-dev-eni-warm coa3-dev-identity --exclusively" in _cdk(calls, "deploy")


def test_an_address_that_is_not_set_is_not_forwarded(tmp_path: Path) -> None:
    """No stand-in is invented for a deploy: the app's own refusal at synth names what is missing."""
    result, calls, _ = _deploy(tmp_path, _CHINA, "--phase", "1")

    assert result.returncode == 0, result.stdout + result.stderr
    for key in ("entry_eip_allocation_id", "entry_ip_address", "launchpad_origin"):
        assert key not in _cdk(calls, "synth")


def _identity_context(argv: list[str]) -> list[str]:
    return [
        argv[i + 1]
        for i, a in enumerate(argv)
        if a == "--context" and argv[i + 1].startswith(("entry_e", "entry_ip", "launchpad_", "idp_realm"))
    ]


def test_no_variable_names_the_realm(tmp_path: Path) -> None:
    """The realm is fixed. A variable that names it or its display name reaches neither synth nor deploy."""
    cdk, _ = _argv_harness._deploy(
        tmp_path, SCL_IDP_REALM="lab", SCL_IDP_REALM_DISPLAY_NAME="统一登录 Lab sign-in", **_GIVEN
    )

    assert {"synth", "deploy"} <= set(cdk)
    for argv in cdk.values():
        assert sorted(_identity_context(argv)) == [
            "entry_eip_allocation_id=eipalloc-0abc",
            "entry_ip_address=203.0.113.10",
            "launchpad_origin=https://203.0.113.20:8443",
        ]
        assert not [a for a in argv if "realm" in a.lower() or "Lab sign-in" in a]


def test_the_launchpad_hosts_own_address_reaches_synth_and_deploy_only_when_given(tmp_path: Path) -> None:
    """Optional: a second address on the console's certificate, known once the Launchpad host exists."""
    (tmp_path / "with").mkdir()
    cdk, _ = _argv_harness._deploy(tmp_path / "with", SCL_LAUNCHPAD_HOST_ADDRESS="203.0.113.30", **_GIVEN)
    assert {"synth", "deploy"} <= set(cdk)
    for argv in cdk.values():
        assert sorted(_identity_context(argv)) == [
            "entry_eip_allocation_id=eipalloc-0abc",
            "entry_ip_address=203.0.113.10",
            "launchpad_host_address=203.0.113.30",
            "launchpad_origin=https://203.0.113.20:8443",
        ]

    (tmp_path / "without").mkdir()
    cdk, _ = _argv_harness._deploy(tmp_path / "without", **_GIVEN)
    for argv in cdk.values():
        assert not [c for c in _identity_context(argv) if c.startswith("launchpad_host_address")]


# ── which identity provider the deployment signs in at ───────────────────────


def test_the_identity_provider_reaches_synth_and_deploy_only_when_it_is_named(tmp_path: Path) -> None:
    """Unset is the bundled provider, and a deploy of it carries no new context key at all."""
    result, calls, _ = _deploy(tmp_path, _CHINA, "--phase", "1", deployed=_OUTPUTS, **_GIVEN)
    assert result.returncode == 0, result.stdout + result.stderr
    for command in ("synth", "deploy"):
        assert "identity_provider" not in _cdk(calls, command)


def test_an_external_identity_provider_reaches_synth_and_deploy_as_context(tmp_path: Path) -> None:
    external = {k: v for k, v in _OUTPUTS.items() if k != "InitializerFunctionName"} | {"IdentityProvider": "external"}
    result, calls, _ = _deploy(
        tmp_path, _CHINA, "--phase", "1", deployed=external, **_GIVEN, SCL_IDENTITY_PROVIDER="external"
    )
    assert result.returncode == 0, result.stdout + result.stderr
    for command in ("synth", "deploy"):
        assert "--context identity_provider=external" in _cdk(calls, command)


def test_a_deploy_that_would_change_the_kind_of_provider_stops_before_any_synth(tmp_path: Path) -> None:
    bundled = {**_OUTPUTS, "InitializerFunctionName": "coa3-dev-idp-init"}
    result, calls, aws_calls = _deploy(
        tmp_path, _CHINA, "--phase", "1", deployed=bundled, **_GIVEN, SCL_IDENTITY_PROVIDER="external"
    )
    assert result.returncode != 0
    assert "would get another identity provider" in result.stderr
    assert "deployed with the bundled one" in result.stderr
    assert not [c for c in calls if " cdk " in f" {c} "]
    assert _no_write(aws_calls)
