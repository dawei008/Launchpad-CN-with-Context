# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""scripts/cn_deploy_config.py: the deployment config written between the two deployment phases.

A deployment with the self-hosted identity provider needs ``oidcSettings`` in SSM
``/<prefix>/config`` before its second phase, and the issuer in it contains the Elastic
IP the first phase allocated. The script builds that value from the identity stack's
outputs, adds the model names (never hard-coded here: they come from a file), keeps
whatever else the parameter already holds, and prints it; ``--write`` stores it.

``aws`` is a stand-in that answers from prepared files. Nothing reaches AWS.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "cn_deploy_config.py"
_spec = importlib.util.spec_from_file_location("cn_deploy_config", _SCRIPT)
assert _spec is not None and _spec.loader is not None
config = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(config)

_JWKS = "http://idp.coa-dev-services.local:8081/idp/realms/platform/protocol/openid-connect/certs"
_OUTPUTS = {
    "IssuerUrl": "https://203.0.113.10:8443/idp/realms/platform",
    "InternalJwksUri": _JWKS,
    "InternalJwksDomain": "coa-dev-services.local",
    "EntryOrigin": "https://203.0.113.10:8443",
    "EntryIpAddress": "203.0.113.10",
    "EntryAllocationId": "eipalloc-0abc",
    "LaunchpadOrigin": "https://203.0.113.20:8443",
}
_MODELS = {
    "bedrockLlmModelId": "query-model",
    "bedrockInductionLlmModelId": "induction-model",
    "bedrockChatModelId": "chat-model",
    "bedrockGroundingLlmModelId": "grounding-model",
    "bedrockEmbedModelId": "embed-model",
    "bedrockEmbedDimensions": 1024,
}


# ── building the value ────────────────────────────────────────────────────


def test_the_oidc_block_is_exactly_what_the_identity_stack_publishes() -> None:
    built = config.build_config(_OUTPUTS, existing={}, models={})

    assert built == {
        "idpType": "OIDC",
        "oidcSettings": {
            "issuerUrl": "https://203.0.113.10:8443/idp/realms/platform",
            # Not a client's id: the audience of the token the Launchpad console's back end forwards.
            "clientId": "coa-console",
            # The MCP command-line proxy's own client.
            "mcpClientId": "coa-mcp-cli",
            "groupClaim": "groups",
            "jwksUri": _JWKS,
        },
        "claimsMappings": [{"groupValue": "Admin", "mappedRoles": ["platform-admin"]}],
    }


def test_the_two_names_are_the_ones_the_app_checks_the_parameter_against() -> None:
    settings = (_SCRIPT.parents[1] / "infra" / "lib" / "constructs" / "cn" / "idp" / "oidc-settings.ts").read_text()
    assert f'IDP_CONSOLE_AUDIENCE = "{config.CLIENT_ID}"' in settings
    assert f'IDP_MCP_CLIENT_ID = "{config.MCP_CLIENT_ID}"' in settings
    assert config.CLIENT_ID != config.MCP_CLIENT_ID
    # No client of a browser is written anywhere.
    assert "coa-web" not in {config.CLIENT_ID, config.MCP_CLIENT_ID}


def test_model_names_come_from_the_file_and_other_keys_of_the_parameter_are_kept() -> None:
    existing = {"allowedOverrideModels": ["a"], "idpType": "COGNITO", "bedrockChatModelId": "old"}
    built = config.build_config(_OUTPUTS, existing=existing, models=_MODELS)

    assert built["allowedOverrideModels"] == ["a"]
    assert built["idpType"] == "OIDC"
    for key, value in _MODELS.items():
        assert built[key] == value
    assert config.missing_model_keys(built) == []


def test_claims_mappings_already_in_the_parameter_are_kept_and_the_admin_mapping_is_ensured() -> None:
    existing = {"claimsMappings": [{"groupValue": "Analysts", "mappedRoles": ["platform-viewer"]}]}
    built = config.build_config(_OUTPUTS, existing=existing, models={})

    assert built["claimsMappings"] == [
        {"groupValue": "Analysts", "mappedRoles": ["platform-viewer"]},
        {"groupValue": "Admin", "mappedRoles": ["platform-admin"]},
    ]
    # Run again on its own output: nothing is added twice.
    assert config.build_config(_OUTPUTS, existing=built, models={}) == built


def test_missing_model_names_are_reported_by_key() -> None:
    built = config.build_config(_OUTPUTS, existing={}, models={"bedrockChatModelId": "chat-model"})

    assert config.missing_model_keys(built) == [
        "bedrockLlmModelId",
        "bedrockInductionLlmModelId",
        "bedrockGroundingLlmModelId",
        "bedrockEmbedModelId",
    ]


@pytest.mark.parametrize(
    ("outputs", "message"),
    [
        ({**_OUTPUTS, "IssuerUrl": ""}, "IssuerUrl"),
        ({k: v for k, v in _OUTPUTS.items() if k != "InternalJwksUri"}, "InternalJwksUri"),
        ({**_OUTPUTS, "IssuerUrl": "http://idp.coa-dev-services.local:8080/idp/realms/platform"}, "public"),
        (
            {
                **_OUTPUTS,
                "InternalJwksUri": "https://203.0.113.10:8443/idp/realms/platform/protocol/openid-connect/certs",
            },
            "8081",
        ),
    ],
)
def test_outputs_that_cannot_be_right_are_refused(outputs: dict[str, str], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        config.build_config(outputs, existing={}, models={})


# ── the realm is part of both addresses, and there is one ─────────────────
# The realm's name is fixed (`platform`); the issuer and the key address written to the
# config must be that realm's. The stack publishes no realm, and none is read.


def test_the_issuer_and_the_key_address_of_the_one_realm_are_accepted() -> None:
    built = config.build_config(_OUTPUTS, existing={}, models=_MODELS)
    assert built["oidcSettings"]["issuerUrl"] == "https://203.0.113.10:8443/idp/realms/platform"
    assert "/idp/realms/platform/protocol/openid-connect/certs" in built["oidcSettings"]["jwksUri"]


@pytest.mark.parametrize("realm", ["lab", "coa", "team-2", "master"])
def test_a_stack_that_says_it_has_another_realm_is_refused(realm: str) -> None:
    """Consistent among themselves, but not the fixed realm: another stack's outputs."""
    outputs = {
        **_OUTPUTS,
        "IdpRealm": realm,
        "IssuerUrl": f"https://203.0.113.10:8443/idp/realms/{realm}",
        "InternalJwksUri": _JWKS.replace("/realms/platform/", f"/realms/{realm}/"),
    }
    with pytest.raises(ValueError, match="IssuerUrl must be"):
        config.build_config(outputs, existing={}, models=_MODELS)


@pytest.mark.parametrize("realm", ["lab", "master", ""])
def test_an_idp_realm_output_is_not_read(realm: str) -> None:
    built = config.build_config({**_OUTPUTS, "IdpRealm": realm}, existing={}, models=_MODELS)
    assert built == config.build_config(_OUTPUTS, existing={}, models=_MODELS)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        # The issuer is another realm's, or longer than a realm's.
        ({"IssuerUrl": "https://203.0.113.10:8443/idp/realms/coa"}, "IssuerUrl must be"),
        ({"IssuerUrl": "https://203.0.113.10:8443/idp/realms/master"}, "IssuerUrl must be"),
        ({"IssuerUrl": "https://203.0.113.10:8443/idp/realms/platform/"}, "IssuerUrl must be"),
        ({"IssuerUrl": "https://203.0.113.10:8443/idp/realms/platform2"}, "IssuerUrl must be"),
        # The issuer is not under the entry's origin.
        ({"IssuerUrl": "https://198.51.100.7:8443/idp/realms/platform"}, "EntryOrigin"),
        # The key address is another realm's.
        ({"InternalJwksUri": _JWKS.replace("/realms/platform/", "/realms/coa/")}, "key address of the realm"),
        ({"InternalJwksUri": _JWKS.replace("/realms/platform/", "/realms/master/")}, "key address of the realm"),
    ],
)
def test_an_address_that_is_not_the_one_realms_is_refused(change: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        config.build_config({**_OUTPUTS, **change}, existing={}, models=_MODELS)


def test_the_realm_is_one_constant_of_the_bundled_providers_module() -> None:
    """Written once, in the one module of ``scripts/`` that knows the bundled provider; nowhere in the script."""
    bundled = config.cn_bundled_idp
    text = Path(bundled.__file__).read_text()
    assert bundled.REALM == "platform"
    assert text.count('"platform"') == 1
    assert "/idp/realms/coa" not in text and "/idp/realms/platform" not in text
    # The initializer's own constant, read from its source: the two must not drift apart.
    initializer = (_SCRIPT.parent.parent / "idp" / "init" / "idp_init.py").read_text()
    assert f'REALM = "{bundled.REALM}"' in initializer.splitlines()
    # The script itself, and the external provider's module, know nothing of that shape.
    for source in (_SCRIPT, _SCRIPT.parent / "lib" / "cn_external_idp.py"):
        assert not re.search(r"realm|openid-connect|/idp/|8081|platform\"", source.read_text(), re.IGNORECASE), source


def test_a_models_file_may_only_hold_model_keys() -> None:
    with pytest.raises(ValueError, match="oidcSettings"):
        config.validate_models({"bedrockChatModelId": "x", "oidcSettings": {}})
    with pytest.raises(ValueError, match="bedrockChatModelId"):
        config.validate_models({"bedrockChatModelId": ""})
    assert config.validate_models(_MODELS) == _MODELS


# ── the command ───────────────────────────────────────────────────────────


def _fake_aws(
    tmp_path: Path,
    *,
    existing: str | None,
    outputs: dict[str, str] | None = None,
    stack_exists: bool = True,
) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    stack_outputs = [{"OutputKey": key, "OutputValue": value} for key, value in (outputs or _OUTPUTS).items()]
    if stack_exists:
        (tmp_path / "outputs.json").write_text(json.dumps(stack_outputs))
    if existing is not None:
        (tmp_path / "existing.txt").write_text(existing)
    aws = bin_dir / "aws"
    aws.write_text(
        "#!/bin/bash\n"
        'printf \'%s\\n\' "$*" >> "$FAKE_AWS_LOG"\n'
        'case "$1 $2" in\n'
        f'  "cloudformation describe-stacks") if [ -f "{tmp_path}/outputs.json" ]; then cat "{tmp_path}/outputs.json"; '
        'else echo "An error occurred (ValidationError) when calling the DescribeStacks operation: '
        'Stack with id coa3-v3-identity does not exist" >&2; exit 254; fi ;;\n'
        f'  "ssm get-parameter") if [ -f "{tmp_path}/existing.txt" ]; then cat "{tmp_path}/existing.txt"; '
        'else echo "An error occurred (ParameterNotFound) when calling GetParameter" >&2; exit 254; fi ;;\n'
        '  "ssm put-parameter") echo "{}" ;;\n'
        # No network stack yet: nothing says whose VPC the environment is in (test_cn_deploy_config_vpc.py).
        '  "cloudformation list-stack-resources") echo "An error occurred (ValidationError) when calling the '
        'ListStackResources operation: Stack with id coa3-v3-network does not exist" >&2; exit 254 ;;\n'
        "esac\n"
        "exit 0\n"
    )
    aws.chmod(0o755)
    return bin_dir


# The deployment every run names: neither has a default (see the tests at the end).
_TARGET = ("--prefix", "coa3", "--env", "v3")


def _run(tmp_path: Path, *args: str, existing: str | None = None) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    bin_dir = _fake_aws(tmp_path, existing=existing)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SCL_", "AWS_"))}
    env.update(
        {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "AWS_REGION": "cn-northwest-1",
            "FAKE_AWS_LOG": str(tmp_path / "aws.log"),
        }
    )
    result = subprocess.run(
        [sys.executable, str(_SCRIPT), *_TARGET, *args], env=env, capture_output=True, text=True, check=False
    )
    log = tmp_path / "aws.log"
    return result, log.read_text().splitlines() if log.exists() else []


def _models_file(tmp_path: Path, models: dict[str, Any] | None = None) -> str:
    path = tmp_path / "models.json"
    path.write_text(json.dumps(models or _MODELS))
    return str(path)


def test_prints_the_value_and_writes_nothing_by_default(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, "--models", _models_file(tmp_path))

    assert result.returncode == 0, result.stderr
    printed = json.loads(result.stdout)
    assert printed["oidcSettings"]["issuerUrl"] == "https://203.0.113.10:8443/idp/realms/platform"
    assert printed["bedrockEmbedModelId"] == "embed-model"
    assert any(c.startswith("cloudformation describe-stacks --stack-name coa3-v3-identity") for c in calls)
    assert any(c.startswith("ssm get-parameter --name /coa3/config") for c in calls)
    assert not any(c.startswith("ssm put-parameter") for c in calls)
    assert "not written" in result.stderr


def test_write_stores_the_same_value_as_a_plain_string_parameter(tmp_path: Path) -> None:
    result, calls = _run(
        tmp_path, "--models", _models_file(tmp_path), "--write", existing='{"allowedOverrideModels": ["a"]}'
    )

    assert result.returncode == 0, result.stderr
    (put,) = [c for c in calls if c.startswith("ssm put-parameter")]
    assert "--name /coa3/config" in put and "--type String" in put and "--overwrite" in put
    assert "--region cn-northwest-1" in put
    stored = json.loads(put.split("--value ", 1)[1].split(" --", 1)[0])
    assert stored == json.loads(result.stdout)
    assert stored["allowedOverrideModels"] == ["a"]


def test_without_model_names_it_says_which_are_missing_and_refuses_to_write(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, "--write")

    assert result.returncode == 1
    assert "bedrockLlmModelId" in result.stderr and "--models" in result.stderr
    assert not any(c.startswith("ssm put-parameter") for c in calls)


def test_a_parameter_that_is_not_json_is_not_overwritten(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, "--models", _models_file(tmp_path), "--write", existing="not json")

    assert result.returncode == 1
    assert "/coa3/config" in result.stderr and "JSON" in result.stderr
    assert not any(c.startswith("ssm put-parameter") for c in calls)


def test_the_prefix_follows_scl_prefix_or_the_option(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, "--prefix", "acme", "--models", _models_file(tmp_path))

    assert result.returncode == 0, result.stderr
    assert any("--stack-name acme-v3-identity" in c for c in calls)
    assert any("--name /acme/config" in c for c in calls)


# ── --check: the stored config against the identity stack ──────────────────
# The parameter is owned by no stack and survives a destroy. A redeployment on
# another address would deploy every verifier with the old, dead issuer.

_ISSUER = _OUTPUTS["IssuerUrl"]
_STORED = {
    "idpType": "OIDC",
    "oidcSettings": {"issuerUrl": _ISSUER, "jwksUri": _JWKS, "clientId": "coa-console", "mcpClientId": "coa-mcp-cli"},
}
# The addresses this environment's addresses stack hands every deploy.
_GIVEN = {
    "SCL_ENTRY_IP_ADDRESS": "203.0.113.10",
    "SCL_ENTRY_EIP_ALLOCATION_ID": "eipalloc-0abc",
    "SCL_LAUNCHPAD_ORIGIN": "https://203.0.113.20:8443",
}


def test_a_stored_issuer_equal_to_the_identity_stacks_passes() -> None:
    assert config.check_config(_STORED, _OUTPUTS) == []


@pytest.mark.parametrize(
    ("change", "named"),
    [
        ({"clientId": "coa-web"}, "clientId"),  # the client of pages that sign in by themselves
        ({"clientId": "coa-mcp-cli"}, "clientId"),
        ({"mcpClientId": "coa-web"}, "mcpClientId"),
        ({"mcpClientId": "coa-console"}, "mcpClientId"),  # one name for both routes
        ({"mcpClientId": None}, "mcpClientId"),
    ],
)
def test_a_parameter_that_names_the_wrong_client_is_refused(change: dict[str, Any], named: str) -> None:
    stored = {**_STORED, "oidcSettings": {**_STORED["oidcSettings"], **change}}
    (problem,) = config.check_config(stored, _OUTPUTS)
    assert f"the stored {named} is" in problem and "it must be" in problem
    rebuilt = config.build_config(_OUTPUTS, existing=stored, models={})
    assert config.check_config(rebuilt, _OUTPUTS) == []


def test_a_config_without_oidc_settings_is_left_to_the_synth_blocker() -> None:
    assert config.check_config({"bedrockLlmModelId": "m"}, _OUTPUTS) == []
    assert config.check_config({}, None) == []


def test_a_stored_issuer_for_another_address_is_refused() -> None:
    moved = {**_OUTPUTS, "IssuerUrl": "https://198.51.100.7:8443/idp/realms/platform", "EntryIpAddress": "198.51.100.7"}
    (problem,) = config.check_config(_STORED, moved)
    assert _ISSUER in problem and "https://198.51.100.7:8443/idp/realms/platform" in problem


def test_a_stored_jwks_address_that_differs_is_refused() -> None:
    other = {**_OUTPUTS, "InternalJwksUri": _JWKS.replace("coa-dev", "coa-prod")}
    (problem,) = config.check_config(_STORED, other)
    assert "jwksUri" in problem


def test_a_stored_issuer_without_an_identity_stack_is_compared_with_the_address_given() -> None:
    (problem,) = config.check_config(_STORED, None)
    assert "no identity stack" in problem and "SCL_ENTRY_EIP_ALLOCATION_ID" in problem
    assert config.check_config(_STORED, None, entry_address="203.0.113.10") == []
    (problem,) = config.check_config(_STORED, None, entry_address="198.51.100.7")
    assert "198.51.100.7" in problem


def test_nothing_in_the_check_assumes_the_identity_stack_owns_an_address() -> None:
    """The stack allocates none (platform/addresses does): no resource of it is listed, nothing is 'reused'."""
    text = _SCRIPT.read_text()
    for stale in ("AWS::EC2::EIP", "owned_addresses", "allocate a new", "reuse"):
        assert stale not in text, stale
    # The one stack whose resources are listed is the network stack (whose VPC is it?).
    assert re.findall(r'"list-stack-resources", "--stack-name", (\w+)', text) == ["network_stack"]


# ── the addresses a deploy is given against the deployed identity stack ───
# The stack allocates no address: the entry's Elastic IP and the Launchpad origin
# are handed in and never change. Other values would silently move the entry.


def test_the_addresses_the_stack_is_deployed_with_pass() -> None:
    assert config.address_problems(_OUTPUTS, _GIVEN) == []


def test_a_first_deployment_has_nothing_to_move() -> None:
    assert config.address_problems(None, _GIVEN) == []
    assert config.address_problems(None, {}) == []


@pytest.mark.parametrize(
    ("variable", "value", "deployed"),
    [
        ("SCL_ENTRY_IP_ADDRESS", "198.51.100.7", "203.0.113.10"),
        ("SCL_ENTRY_EIP_ALLOCATION_ID", "eipalloc-0other", "eipalloc-0abc"),
        ("SCL_LAUNCHPAD_ORIGIN", "https://198.51.100.8:8443", "https://203.0.113.20:8443"),
        ("SCL_LAUNCHPAD_ORIGIN", "https://203.0.113.20:9443", "https://203.0.113.20:8443"),
    ],
)
def test_a_deploy_that_would_move_an_address_is_refused(variable: str, value: str, deployed: str) -> None:
    (problem,) = config.address_problems(_OUTPUTS, {**_GIVEN, variable: value})
    assert value in problem and deployed in problem and variable in problem


def test_every_moved_address_is_named() -> None:
    other = {
        "SCL_ENTRY_IP_ADDRESS": "198.51.100.7",
        "SCL_ENTRY_EIP_ALLOCATION_ID": "eipalloc-0other",
        "SCL_LAUNCHPAD_ORIGIN": "https://198.51.100.8:8443",
    }
    assert len(config.address_problems(_OUTPUTS, other)) == 3


def test_a_value_that_is_not_given_is_left_to_the_synth() -> None:
    """The app refuses to synthesize without the three; this check only compares what it is given."""
    assert config.address_problems(_OUTPUTS, {}) == []
    assert config.address_problems(_OUTPUTS, {"SCL_ENTRY_IP_ADDRESS": "  "}) == []
    assert config.address_problems(_OUTPUTS, {"SCL_ENTRY_IP_ADDRESS": "203.0.113.10"}) == []


def test_a_stack_that_publishes_no_launchpad_origin_is_not_compared_on_it() -> None:
    older = {k: v for k, v in _OUTPUTS.items() if k != "LaunchpadOrigin"}
    assert config.address_problems(older, _GIVEN) == []
    (problem,) = config.address_problems(older, {**_GIVEN, "SCL_ENTRY_IP_ADDRESS": "198.51.100.7"})
    assert "198.51.100.7" in problem


def _check(tmp_path: Path, *args: str, stored: Any, **fake: Any) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    bin_dir = _fake_aws(tmp_path, existing=None if stored is None else json.dumps(stored), **fake)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SCL_", "AWS_"))}
    env.update(
        {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "AWS_REGION": "cn-northwest-1",
            "FAKE_AWS_LOG": str(tmp_path / "aws.log"),
        }
    )
    result = subprocess.run(
        [sys.executable, str(_SCRIPT), *_TARGET, "--check", *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    log = tmp_path / "aws.log"
    return result, log.read_text().splitlines() if log.exists() else []


def test_check_passes_reads_only_and_prints_no_config(tmp_path: Path) -> None:
    result, calls = _check(tmp_path, stored=_STORED)

    assert result.returncode == 0, result.stderr
    assert "matches the identity stack" in result.stdout
    assert "oidcSettings" not in result.stdout
    assert {" ".join(c.split()[:2]) for c in calls} == {
        "cloudformation list-stack-resources",
        "cloudformation describe-stacks",
        "ssm get-parameter",
    }


def test_check_fails_with_both_issuers_when_the_address_changed(tmp_path: Path) -> None:
    moved = {**_OUTPUTS, "IssuerUrl": "https://198.51.100.7:8443/idp/realms/platform", "EntryIpAddress": "198.51.100.7"}
    result, calls = _check(tmp_path, stored=_STORED, outputs=moved)

    assert result.returncode == 1
    assert _ISSUER in result.stderr and "198.51.100.7" in result.stderr
    assert "cn_deploy_config.py" in result.stderr and "--write" in result.stderr
    assert not any(c.startswith("ssm put-parameter") for c in calls)


def test_check_fails_when_a_stored_issuer_has_no_identity_stack_behind_it(tmp_path: Path) -> None:
    result, _ = _check(tmp_path, stored=_STORED, stack_exists=False)
    assert result.returncode == 1
    assert "no identity stack" in result.stderr

    reused, _ = _check(tmp_path, "--entry-address", "203.0.113.10", stored=_STORED, stack_exists=False)
    assert reused.returncode == 0, reused.stderr


def test_check_passes_when_nothing_is_stored_yet(tmp_path: Path) -> None:
    result, _ = _check(tmp_path, stored=None, stack_exists=False)
    assert result.returncode == 0, result.stderr
    assert "no oidcSettings" in result.stdout


def test_check_fails_when_it_cannot_read(tmp_path: Path) -> None:
    result, _ = _check(tmp_path, stored="not an object")
    assert result.returncode == 1


def test_check_refuses_addresses_other_than_the_deployed_stacks(tmp_path: Path) -> None:
    """The stored config and the stack agree, but this deploy is handed another environment's addresses."""
    for option, value, deployed in (
        ("--entry-address", "198.51.100.7", "203.0.113.10"),
        ("--entry-allocation-id", "eipalloc-0other", "eipalloc-0abc"),
        ("--launchpad-origin", "https://198.51.100.8:8443", "https://203.0.113.20:8443"),
    ):
        result, calls = _check(tmp_path, option, value, stored=_STORED)
        assert result.returncode == 1, option
        assert value in result.stderr and deployed in result.stderr
        assert "would be moved" in result.stderr
        # What to deploy with instead: the deployed stack's own three values.
        assert (
            "SCL_ENTRY_IP_ADDRESS=203.0.113.10 SCL_ENTRY_EIP_ALLOCATION_ID=eipalloc-0abc "
            "SCL_LAUNCHPAD_ORIGIN=https://203.0.113.20:8443"
        ) in result.stderr
        assert not any(c.startswith("ssm put-parameter") for c in calls)
        assert not any("list-stack-resources" in c and "coa3-v3-identity" in c for c in calls)
    passed, _ = _check(
        tmp_path,
        "--entry-address", "203.0.113.10", "--entry-allocation-id", "eipalloc-0abc",
        "--launchpad-origin", "https://203.0.113.20:8443",
        stored=_STORED,
    )  # fmt: skip
    assert passed.returncode == 0, passed.stderr


def test_check_compares_the_addresses_even_when_no_config_is_stored_yet(tmp_path: Path) -> None:
    result, _ = _check(tmp_path, "--entry-address", "198.51.100.7", stored=None)
    assert result.returncode == 1
    assert "would be moved" in result.stderr


# ── --check-addresses: phase 1, which deploys the identity stack itself ────


# What the phase-1 check reads: the network stack's resources (whose VPC is the environment in?),
# then the identity stack's outputs.
_ADDRESS_CHECK_READS = ["cloudformation list-stack-resources", "cloudformation describe-stacks"]


def _check_addresses(
    tmp_path: Path, *args: str, stack_exists: bool = True, **env_extra: str
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    bin_dir = _fake_aws(tmp_path, existing=json.dumps(_STORED), stack_exists=stack_exists)
    if not stack_exists and (tmp_path / "outputs.json").exists():
        (tmp_path / "outputs.json").unlink()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SCL_", "AWS_"))}
    env.update(
        {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "AWS_REGION": "cn-northwest-1",
            "FAKE_AWS_LOG": str(tmp_path / "aws.log"),
            **env_extra,
        }
    )
    (tmp_path / "aws.log").unlink(missing_ok=True)
    result = subprocess.run(
        [sys.executable, str(_SCRIPT), *_TARGET, "--check-addresses", *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    log = tmp_path / "aws.log"
    return result, log.read_text().splitlines() if log.exists() else []


def test_check_addresses_passes_on_the_deployed_stacks_addresses_and_only_reads_the_stack(tmp_path: Path) -> None:
    result, calls = _check_addresses(tmp_path, **_GIVEN)

    assert result.returncode == 0, result.stderr
    assert "are the identity stack coa3-v3-identity's" in result.stdout
    # One read of each stack; the stored config is phase 2's business, and nothing is written.
    assert [" ".join(c.split()[:2]) for c in calls] == _ADDRESS_CHECK_READS
    assert "--stack-name coa3-v3-network" in calls[0]
    assert "--stack-name coa3-v3-identity" in calls[1]


def test_check_addresses_passes_before_the_first_deployment(tmp_path: Path) -> None:
    result, calls = _check_addresses(tmp_path, stack_exists=False, **_GIVEN)

    assert result.returncode == 0, result.stderr
    assert "no identity stack coa3-v3-identity yet" in result.stdout
    assert [" ".join(c.split()[:2]) for c in calls] == _ADDRESS_CHECK_READS


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("SCL_ENTRY_IP_ADDRESS", "198.51.100.7"),
        ("SCL_ENTRY_EIP_ALLOCATION_ID", "eipalloc-0other"),
        ("SCL_LAUNCHPAD_ORIGIN", "https://198.51.100.8:8443"),
    ],
)
def test_check_addresses_refuses_another_environments_value_from_the_environment(
    tmp_path: Path, variable: str, value: str
) -> None:
    result, calls = _check_addresses(tmp_path, **{**_GIVEN, variable: value})

    assert result.returncode == 1
    assert value in result.stderr and variable in result.stderr
    assert "would be moved" in result.stderr and "platform/addresses" in result.stderr
    assert [" ".join(c.split()[:2]) for c in calls] == _ADDRESS_CHECK_READS


def test_check_addresses_fails_closed_when_the_stack_cannot_be_read(tmp_path: Path) -> None:
    bin_dir = _fake_aws(tmp_path, existing=None)
    (bin_dir / "aws").write_text(
        '#!/bin/bash\n[ "$2" = list-stack-resources ] && { echo "Stack with id x does not exist" >&2; exit 254; }\n'
        'echo "An error occurred (AccessDenied) when calling DescribeStacks" >&2\nexit 254\n'
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SCL_", "AWS_"))}
    env.update({"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "AWS_REGION": "cn-northwest-1", **_GIVEN})
    result = subprocess.run(
        [sys.executable, str(_SCRIPT), *_TARGET, "--check-addresses"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "cannot read the outputs of coa3-v3-identity" in result.stderr


@pytest.mark.parametrize("extra", [["--check"], ["--write"], ["--models", "models.json"]])
def test_check_addresses_is_a_mode_of_its_own(tmp_path: Path, extra: list[str]) -> None:
    result, calls = _check_addresses(tmp_path, *extra, **_GIVEN)
    assert result.returncode == 2
    assert calls == []


def test_check_takes_the_addresses_from_the_environment(tmp_path: Path) -> None:
    bin_dir = _fake_aws(tmp_path, existing=json.dumps(_STORED))
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SCL_", "AWS_"))}
    env.update(
        {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "AWS_REGION": "cn-northwest-1",
            "FAKE_AWS_LOG": str(tmp_path / "aws.log"),
            "SCL_ENTRY_IP_ADDRESS": "198.51.100.7",
        }
    )
    result = subprocess.run(
        [sys.executable, str(_SCRIPT), *_TARGET, "--check"], env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode == 1
    assert "198.51.100.7" in result.stderr


def test_roles_an_operator_added_to_the_admin_mapping_are_kept() -> None:
    """Building the config again keeps the roles already mapped to the administrators' group."""
    existing = {"claimsMappings": [{"groupValue": "Admin", "mappedRoles": ["auditor", "platform-admin"]}]}
    built = config.build_config(_OUTPUTS, existing=existing, models=_MODELS)
    assert built["claimsMappings"] == [{"groupValue": "Admin", "mappedRoles": ["platform-admin", "auditor"]}]


def test_the_parameter_is_read_decrypted_as_the_app_reads_it(tmp_path: Path) -> None:
    _, calls = _run(tmp_path, "--models", _models_file(tmp_path))
    (read,) = [c for c in calls if c.startswith("ssm get-parameter")]
    assert "--with-decryption" in read


@pytest.mark.parametrize(
    "models",
    [
        {"allowedOverrideModels": "model-a,model-b"},
        {"allowedOverrideModels": ["model-a", ""]},
        {"allowedOverrideModels": ["model-a,model-b"]},
        {"allowedOverrideModels": [1]},
        {"bedrockEmbedDimensions": "1024"},
        {"bedrockEmbedDimensions": 0},
        {"bedrockEmbedDimensions": True},
    ],
)
def test_a_models_file_the_synth_would_refuse_or_misread_is_refused_here(models: dict[str, Any]) -> None:
    """The between-phases step must not write a config phase 2 then refuses."""
    with pytest.raises(ValueError):
        config.validate_models({**_MODELS, **models})


def test_a_list_of_override_models_is_accepted() -> None:
    models = {**_MODELS, "allowedOverrideModels": ["model-a", "model-b"]}
    assert config.validate_models(models) == models


@pytest.mark.parametrize("value", ["https://203.0.113.10:8443/idp/realms/platform", ["x"], 1])
def test_check_fails_on_oidc_settings_that_are_not_an_object(tmp_path: Path, value: Any) -> None:
    """``oidcSettings`` must be an object."""
    assert config.check_config({"oidcSettings": value}, _OUTPUTS) != []
    result, _ = _check(tmp_path, stored={"oidcSettings": value})
    assert result.returncode == 1
    assert "oidcSettings is not an object" in result.stderr


# ── Which deployment ─────────────────────────────────────────────────────────
# /<prefix>/config is named by the prefix alone and `--write` overwrites it. With a
# default prefix, a run that forgets the option would write over another deployment's config.


def _bare(tmp_path: Path, *args: str, **extra_env: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run the script with exactly ``args``: no deployment is named unless the test names one."""
    bin_dir = _fake_aws(tmp_path, existing=None)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SCL_", "AWS_"))}
    env.update(
        {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "AWS_REGION": "cn-northwest-1",
            "FAKE_AWS_LOG": str(tmp_path / "aws.log"),
            **extra_env,
        }
    )
    result = subprocess.run([sys.executable, str(_SCRIPT), *args], env=env, capture_output=True, text=True, check=False)
    log = tmp_path / "aws.log"
    return result, log.read_text().splitlines() if log.exists() else []


@pytest.mark.parametrize("mode", [(), ("--write",), ("--check",)])
@pytest.mark.parametrize(
    ("target", "reason"),
    [
        ((), "no resource prefix was given and there is no default"),
        (("--env", "v3"), "no resource prefix was given and there is no default"),
        (("--prefix", "coa3"), "no environment name was given and there is no default"),
    ],
)
def test_no_default_prefix_or_environment(
    tmp_path: Path, mode: tuple[str, ...], target: tuple[str, ...], reason: str
) -> None:
    result, calls = _bare(tmp_path, *target, *mode)

    assert result.returncode == 2
    assert reason in result.stderr
    assert calls == []
    assert result.stdout == ""


@pytest.mark.parametrize("mode", [(), ("--write",), ("--check",)])
@pytest.mark.parametrize(("prefix", "env"), [("coa", "dev"), ("COA", "dev"), ("coa", "v3")])
def test_the_frozen_live_environment_is_refused_before_any_aws_call(
    tmp_path: Path, mode: tuple[str, ...], prefix: str, env: str
) -> None:
    result, calls = _bare(tmp_path, "--prefix", prefix, "--env", env, *mode)

    assert result.returncode == 2
    assert "refusing to run" in result.stderr
    assert "frozen live environment" in result.stderr
    assert calls == []


def test_a_frozen_prefix_from_the_environment_is_refused_too(tmp_path: Path) -> None:
    result, calls = _bare(tmp_path, "--env", "dev", "--write", SCL_PREFIX="coa")

    assert result.returncode == 2
    assert "frozen live environment" in result.stderr
    assert calls == []


def test_the_prefix_may_come_from_scl_prefix(tmp_path: Path) -> None:
    result, calls = _bare(tmp_path, "--env", "v3", "--models", _models_file(tmp_path), SCL_PREFIX="acme")

    assert result.returncode == 0, result.stderr
    assert any("--stack-name acme-v3-identity" in c for c in calls)
    assert any("--name /acme/config" in c for c in calls)
