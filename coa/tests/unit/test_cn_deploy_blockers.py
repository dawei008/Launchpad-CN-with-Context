# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""scripts/cn_deploy_blockers.py and the deploy.sh steps built on it.

A stack whose wiring is incomplete, or that was synthesized with stand-in values,
carries a deploy blocker in its template (a CloudFormation rule that can never
hold). CloudFormation refuses such a stack by itself, when a change set is executed
(a change set can still be created for it); ``deploy.sh`` reads the
synthesized templates and refuses first, with the reasons, before anything is
built or pushed. The same script selects the stacks of a deployment phase.

Every run here uses a copy of the scripts with a fake ``pnpm`` (which "synthesizes"
templates from a fixture) and a fake ``aws``. Nothing reaches AWS.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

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

_spec = importlib.util.spec_from_file_location("cn_deploy_blockers", _SCRIPTS / "cn_deploy_blockers.py")
assert _spec is not None and _spec.loader is not None
blockers = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(blockers)


def _template(*reasons: tuple[str, str]) -> dict[str, Any]:
    rules: dict[str, Any] = {"CheckBootstrapVersion": {"Assertions": [{"Assert": {}, "AssertDescription": "cdk"}]}}
    for blocker_id, reason in reasons:
        rules[f"DeployBlocker{blocker_id}"] = {
            "Assertions": [
                {
                    "Assert": {"Fn::Equals": [{"Ref": "DeployBlockerState"}, "deployable"]},
                    "AssertDescription": f"NOT DEPLOYABLE ({blocker_id}): {reason}",
                }
            ]
        }
    return {"Resources": {"Q": {"Type": "AWS::SQS::Queue"}}, "Rules": rules}


def _cdk_out(directory: Path, stacks: dict[str, dict[str, Any]]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    for name, template in stacks.items():
        (directory / f"{name}.template.json").write_text(json.dumps(template))
    return directory


# ── the script ────────────────────────────────────────────────────────────


def test_lists_the_blockers_of_every_stack_and_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = _cdk_out(
        tmp_path / "cdk.out",
        {
            "coa3-dev-network": _template(),
            "coa3-dev-api": _template(("Stage2ApiAuth", "methods still use the authorizer")),
            "coa3-dev-serve": _template(("LlmGateway", "placeholder gateway"), ("Stage2RuntimeInboundAuth", "jwt")),
        },
    )
    assert blockers.main([str(out)]) == 1
    printed = capsys.readouterr()
    assert "coa3-dev-api: NOT DEPLOYABLE (Stage2ApiAuth): methods still use the authorizer" in printed.err
    assert "coa3-dev-serve: NOT DEPLOYABLE (LlmGateway): placeholder gateway" in printed.err
    assert "coa3-dev-serve: NOT DEPLOYABLE (Stage2RuntimeInboundAuth): jwt" in printed.err
    assert "coa3-dev-network" not in printed.err
    assert "3 deploy blocker(s) in 2 of 3 stack(s)" in printed.err


def test_passes_when_no_selected_stack_is_blocked(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = _cdk_out(
        tmp_path / "cdk.out",
        {"coa3-dev-network": _template(), "coa3-dev-identity": _template(), "coa3-dev-api": _template(("X", "later"))},
    )
    # Only the named stacks count: a first-phase deploy is not held up by a later stack.
    assert blockers.main([str(out), "coa3-dev-network", "coa3-dev-identity"]) == 0
    assert "no deploy blocker in 2 stack(s)" in capsys.readouterr().out
    assert blockers.main([str(out)]) == 1


def test_an_unknown_stack_or_an_empty_directory_is_an_error_not_a_pass(tmp_path: Path) -> None:
    out = _cdk_out(tmp_path / "cdk.out", {"coa3-dev-network": _template()})
    assert blockers.main([str(out), "coa3-dev-missing"]) == 2
    (tmp_path / "empty").mkdir()
    assert blockers.main([str(tmp_path / "empty")]) == 2
    assert blockers.main([str(tmp_path / "absent")]) == 2


def test_the_cdk_bootstrap_rule_is_not_a_blocker(tmp_path: Path) -> None:
    out = _cdk_out(tmp_path / "cdk.out", {"coa3-dev-network": _template()})
    assert blockers.blockers_of(json.loads((out / "coa3-dev-network.template.json").read_text())) == {}
    assert blockers.main([str(out)]) == 0


def test_a_template_left_by_an_earlier_synth_is_not_a_stack_of_this_one(tmp_path: Path) -> None:
    """CDK does not clean cdk.out; the manifest says which stacks this synth has."""
    out = _cdk_out(
        tmp_path / "cdk.out",
        {"coa3-dev-network": _template(), "coa3-dev-identity": _template(("IdpAdminEmail", "stale"))},
    )
    manifest = {
        "artifacts": {
            "coa3-dev-network.assets": {"type": "cdk:asset-manifest"},
            "coa3-dev-network": {
                "type": "aws:cloudformation:stack",
                "properties": {"templateFile": "coa3-dev-network.template.json"},
            },
        }
    }
    (out / "manifest.json").write_text(json.dumps(manifest))

    assert list(blockers.stack_templates(out)) == ["coa3-dev-network"]
    assert blockers.main([str(out)]) == 0
    # Naming the stale stack is an error, not a pass.
    assert blockers.main([str(out), "coa3-dev-identity"]) == 2


def test_a_synth_output_that_cannot_be_trusted_is_an_error_not_a_pass_and_not_a_blocker(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A synth output that lists a template it does not hold cannot be trusted."""
    out = _cdk_out(tmp_path / "cdk.out", {"coa3-dev-network": _template()})
    listed = {"type": "aws:cloudformation:stack", "properties": {"templateFile": "coa3-dev-api.template.json"}}
    network = {"type": "aws:cloudformation:stack", "properties": {"templateFile": "coa3-dev-network.template.json"}}
    (out / "manifest.json").write_text(json.dumps({"artifacts": {"coa3-dev-network": network, "coa3-dev-api": listed}}))
    assert blockers.main([str(out)]) == 2
    assert "lists the stack coa3-dev-api, but its template" in capsys.readouterr().err

    (out / "manifest.json").write_text("{ not json")
    assert blockers.main([str(out)]) == 2
    assert "cannot read" in capsys.readouterr().err

    (out / "manifest.json").write_text(json.dumps({"artifacts": {"coa3-dev-network": network}}))
    (out / "coa3-dev-network.template.json").write_text("{ not json")
    assert blockers.main([str(out)]) == 2


# ── deploy.sh ─────────────────────────────────────────────────────────────

# `pnpm ... cdk synth` copies the fixture templates into infra/cdk.out, as a real synth would write them,
# next to an asset manifest without an asset: deploy.sh runs from a git checkout, so the build
# contexts of the synth are looked at before the blockers (tests/unit/test_cn_image_context_check.py).
_FAKE_PNPM = """#!/bin/bash
printf '%s\\n' "$*" >> "$CALL_LOG"
case " $* " in
  *" cdk synth "*) mkdir -p infra/cdk.out && echo '{}' > infra/cdk.out/app.assets.json
    cp "$FAKE_CDK_OUT"/*.template.json infra/cdk.out/ ;;
  *" cdk publish-assets "*) [ -n "${ENGINE_SEEN:-}" ] && printf '%s\\n' "${CDK_DOCKER:-}" > "$ENGINE_SEEN" ;;
esac
exit 0
"""

# FAKE_STORED_ISSUER: the issuer /coa3/config holds (unset: the parameter does not exist).
# FAKE_IDENTITY_ISSUER: the deployed identity stack's (unset: no such stack).
_FAKE_AWS = """#!/bin/bash
printf '%s\\n' "$*" >> "$FAKE_AWS_LOG"
case "$1 $2" in
  "sts get-caller-identity") echo 123456789012 ;;
  "configure get") exit 1 ;;
  "ssm get-parameter")
    [ -n "${FAKE_STORED_ISSUER:-}" ] || { echo "An error occurred (ParameterNotFound)" >&2; exit 254; }
    echo "{\\"oidcSettings\\":{\\"issuerUrl\\":\\"$FAKE_STORED_ISSUER\\",\\"jwksUri\\":\\"http://idp:8081/certs\\",\\"clientId\\":\\"coa-console\\",\\"mcpClientId\\":\\"coa-mcp-cli\\"}}" ;;
  "cloudformation describe-stacks")
    case "$*" in
      *-identity*)
        [ -n "${FAKE_IDENTITY_ISSUER:-}" ] || { echo "Stack with id coa3-dev-identity does not exist" >&2; exit 254; }
        echo "[{\\"OutputKey\\":\\"IssuerUrl\\",\\"OutputValue\\":\\"$FAKE_IDENTITY_ISSUER\\"},
               {\\"OutputKey\\":\\"InternalJwksUri\\",\\"OutputValue\\":\\"http://idp:8081/certs\\"},
               {\\"OutputKey\\":\\"EntryIpAddress\\",\\"OutputValue\\":\\"203.0.113.10\\"},
               {\\"OutputKey\\":\\"EntryAllocationId\\",\\"OutputValue\\":\\"eipalloc-0abc\\"}]" ;;
      *) echo "" ;;
    esac ;;
  *) echo "" ;;
esac
exit 0
"""


def _stub_python3(bin_dir: Path, *, every_check: int | None, blocker_check: int | None) -> None:
    """Stands in for a host where the interpreter cannot run the deploy's own checks.

    The checks are the stored config against the identity stack and the deploy blockers: both
    exit with `every_check`, or only the deploy-blocker check exits with `blocker_check`.
    Everything else python3 is asked for runs. Without any python3 the script stops at its
    first lines, long before these checks (tests/unit/test_script_targets.py).
    """
    if every_check is not None:
        pattern, status = "*cn_deploy_blockers.py | *cn_deploy_config.py", every_check
    elif blocker_check is not None:
        pattern, status = "*cn_deploy_blockers.py", blocker_check
    else:
        return
    real = shutil.which("python3")
    assert real is not None
    (bin_dir / "python3").write_text(
        f'#!/bin/bash\ncase "$1" in {pattern}) exit {status} ;; esac\nexec "{real}" "$@"\n'
    )
    (bin_dir / "python3").chmod(0o755)


def _deploy(
    tmp_path: Path,
    region: str,
    stacks: dict[str, dict[str, Any]],
    *args: str,
    python3_exit: int | None = None,
    blockers_exit: int | None = None,
    **overrides: str,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    scripts = tmp_path / "repo" / "scripts"
    (scripts / "lib").mkdir(parents=True)
    for name in ("deploy.sh", "cn_deploy_blockers.py", "cn_image_context_check.py", "cn_deploy_config.py"):
        shutil.copy(_SCRIPTS / name, scripts / name)
    for lib in _LIBS:
        shutil.copy(_SCRIPTS / "lib" / lib, scripts / "lib" / lib)
    copy_guard(scripts / "lib")
    preflight = scripts / "preflight-deploy.sh"
    preflight.write_text('#!/bin/bash\necho "preflight-deploy.sh $*" >> "$CALL_LOG"\nexit 0\n')
    preflight.chmod(0o755)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("pnpm", _FAKE_PNPM), ("aws", _FAKE_AWS)):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    _stub_python3(bin_dir, every_check=python3_exit, blocker_check=blockers_exit)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SCL_", "AWS_", "CDK_"))}
    env.update(
        {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(tmp_path),
            # The deployment is named and the copy is a release checkout (deploy_fixtures.py).
            "SCL_PREFIX": PREFIX,
            "SCL_EXPECT_COMMIT": release_commit(tmp_path / "repo"),
            "AWS_REGION": region,
            "FAKE_AWS_LOG": str(tmp_path / "aws.log"),
            "CALL_LOG": str(tmp_path / "calls.log"),
            "FAKE_CDK_OUT": str(_cdk_out(tmp_path / "fixture", stacks)),
            "CDK_DOCKER": "docker",
            **overrides,
        }
    )
    result = subprocess.run(
        ["bash", str(scripts / "deploy.sh"), "dev", *args], env=env, capture_output=True, text=True, check=False
    )
    log = tmp_path / "calls.log"
    return result, log.read_text().splitlines() if log.exists() else []


def _cdk(calls: list[str], verb: str) -> list[str]:
    return [c for c in calls if f" cdk {verb} " in f" {c} "]


_PHASE_ONE = {"coa3-dev-network": _template(), "coa3-dev-eni-warm": _template(), "coa3-dev-identity": _template()}
_BLOCKED_PHASE_TWO = {
    **_PHASE_ONE,
    "coa3-dev-auth": _template(("OidcSettings", "the config has no oidcSettings")),
    "coa3-dev-api": _template(("Stage2ApiAuth", "methods still use the authorizer")),
}


def test_deploy_refuses_before_any_deploy_when_a_stack_is_blocked(tmp_path: Path) -> None:
    result, calls = _deploy(tmp_path, _CHINA, _BLOCKED_PHASE_TWO)

    assert result.returncode == 1
    assert "coa3-dev-api: NOT DEPLOYABLE (Stage2ApiAuth): methods still use the authorizer" in result.stderr
    assert "coa3-dev-auth: NOT DEPLOYABLE (OidcSettings)" in result.stderr
    assert "Refusing to deploy" in result.stderr
    assert len(_cdk(calls, "synth")) == 1
    assert _cdk(calls, "deploy") == [] and _cdk(calls, "publish-assets") == []


def test_phase_one_deploys_exactly_the_three_stacks_and_is_not_held_up_by_later_ones(tmp_path: Path) -> None:
    result, calls = _deploy(tmp_path, _CHINA, _BLOCKED_PHASE_TWO, "--phase", "1")

    assert result.returncode == 0, result.stdout + result.stderr
    (deploy,) = _cdk(calls, "deploy")
    assert "cdk deploy coa3-dev-network coa3-dev-eni-warm coa3-dev-identity --exclusively " in deploy
    assert "--all" not in deploy
    assert "phase 1" in result.stdout


def test_phase_one_is_refused_when_one_of_its_own_stacks_is_blocked(tmp_path: Path) -> None:
    stacks = {**_PHASE_ONE, "coa3-dev-identity": _template(("Stage2Entry", "the entry is not wired"))}
    result, calls = _deploy(tmp_path, _CHINA, stacks, "--phase", "1")

    assert result.returncode == 1
    assert "coa3-dev-identity: NOT DEPLOYABLE (Stage2Entry): the entry is not wired" in result.stderr
    assert _cdk(calls, "deploy") == []


def test_phase_two_and_no_phase_deploy_everything(tmp_path: Path) -> None:
    for args in (("--phase", "2"), ()):
        result, calls = _deploy(tmp_path / f"run{len(args)}", _CHINA, _PHASE_ONE, *args)
        assert result.returncode == 0, result.stdout + result.stderr
        (deploy,) = _cdk(calls, "deploy")
        assert "cdk deploy --all --context env=dev --context resource_prefix=coa3 --require-approval=never" in deploy


def test_the_phase_can_come_from_the_environment_and_honours_the_prefix(tmp_path: Path) -> None:
    stacks = {name.replace("coa3-", "acme-"): template for name, template in _PHASE_ONE.items()}
    result, calls = _deploy(tmp_path, _CHINA, stacks, SCL_DEPLOY_PHASE="1", SCL_PREFIX="acme")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "cdk deploy acme-dev-network acme-dev-eni-warm acme-dev-identity --exclusively " in _cdk(calls, "deploy")[0]


def test_an_unknown_phase_or_argument_is_refused(tmp_path: Path) -> None:
    for index, args in enumerate((("--phase", "3"), ("--phase",), ("--frobnicate",))):
        result, calls = _deploy(tmp_path / f"run{index}", _CHINA, _PHASE_ONE, *args)
        assert result.returncode == 1, args
        assert calls == []


def test_assets_can_be_published_first_or_only(tmp_path: Path) -> None:
    result, calls = _deploy(tmp_path / "first", _CHINA, _PHASE_ONE, "--phase", "1", "--publish-assets-first")
    assert result.returncode == 0, result.stdout + result.stderr
    (publish,) = _cdk(calls, "publish-assets")
    stacks = "coa3-dev-network coa3-dev-eni-warm coa3-dev-identity"
    assert f"cdk publish-assets --unstable=publish-assets {stacks} --exclusively" in publish
    assert "--context env=dev" in publish
    # Published before the deploy starts.
    assert calls.index(publish) < calls.index(_cdk(calls, "deploy")[0])

    result, calls = _deploy(tmp_path / "only", _CHINA, _PHASE_ONE, "--publish-assets-only")
    assert result.returncode == 0, result.stdout + result.stderr
    (publish,) = _cdk(calls, "publish-assets")
    assert "cdk publish-assets --unstable=publish-assets --all " in publish
    assert _cdk(calls, "deploy") == []

    result, calls = _deploy(tmp_path / "env", _CHINA, _PHASE_ONE, SCL_PUBLISH_ASSETS_FIRST="true")
    assert len(_cdk(calls, "publish-assets")) == 1 and len(_cdk(calls, "deploy")) == 1


def test_asset_publishing_keeps_the_container_engine_the_caller_chose(tmp_path: Path) -> None:
    """CDK_DOCKER names the engine (or a wrapper script): the CDK CLI must see the caller's value."""
    seen = tmp_path / "engine-seen.txt"
    result, _ = _deploy(
        tmp_path,
        _CHINA,
        _PHASE_ONE,
        "--publish-assets-only",
        CDK_DOCKER="/opt/wrappers/docker-hostnet",
        ENGINE_SEEN=str(seen),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert seen.read_text().strip() == "/opt/wrappers/docker-hostnet"


# The refusal must not fail open. Whatever stops the check from
# giving a clean "no blocker" (exit 0) stops the deploy.
_NOT_CHECKED = "Refusing to deploy: the deploy-blocker check did not complete"


def test_a_phase_stack_missing_from_the_synth_output_stops_the_deploy(tmp_path: Path) -> None:
    """Exit 2 of the check: phase 1 names stacks the synth output lacks."""
    result, calls = _deploy(tmp_path, _CHINA, {"coa3-dev-network": _template()}, "--phase", "1")

    assert result.returncode == 1
    assert f"{_NOT_CHECKED} (exit 2)" in result.stderr
    assert _cdk(calls, "deploy") == []
    assert _cdk(calls, "publish-assets") == []


def test_a_synth_that_left_no_template_stops_the_deploy(tmp_path: Path) -> None:
    """Exit 2 of the check: nothing to read in infra/cdk.out."""
    result, calls = _deploy(tmp_path, _CHINA, {})

    assert result.returncode == 1
    assert f"{_NOT_CHECKED} (exit 2)" in result.stderr
    assert _cdk(calls, "deploy") == []


def test_a_blocked_stack_stops_the_deploy_with_exit_one_of_the_check(tmp_path: Path) -> None:
    result, calls = _deploy(tmp_path, _CHINA, {"coa3-dev-api": _template(("EntryApiAuth", "not wired yet"))})

    assert result.returncode == 1
    assert "coa3-dev-api: NOT DEPLOYABLE (EntryApiAuth): not wired yet" in result.stderr
    assert "Refusing to deploy: the stack(s) above are not deployable yet" in result.stderr
    assert _cdk(calls, "deploy") == []


@pytest.mark.parametrize("code", [127, 126, 3])
def test_a_check_that_cannot_run_stops_the_deploy(tmp_path: Path, code: int) -> None:
    """Exit 127 is what the shell reports when there is no python3 at all."""
    result, calls = _deploy(tmp_path, _CHINA, {"coa3-dev-network": _template()}, blockers_exit=code)

    assert result.returncode == 1
    assert f"{_NOT_CHECKED} (exit {code})" in result.stderr
    assert _cdk(calls, "deploy") == []


def test_a_deploy_with_nothing_blocked_publishes_no_assets_first_and_deploys_everything(tmp_path: Path) -> None:
    result, calls = _deploy(tmp_path, _CHINA, {"coa3-dev-network": _template(), "coa3-dev-api": _template()})

    assert result.returncode == 0, result.stdout + result.stderr
    assert _cdk(calls, "publish-assets") == []
    (deploy,) = _cdk(calls, "deploy")
    assert "cdk deploy --all --context env=dev --context resource_prefix=coa3 --require-approval=never" in deploy


# ── the stored config against the identity stack ──────────────────────────

_OLD = "https://203.0.113.10:8443/idp/realms/coa"
_NEW = "https://198.51.100.7:8443/idp/realms/coa"
_ALL = {"coa3-dev-network": _template(), "coa3-dev-identity": _template(), "coa3-dev-api": _template()}
# deploy.sh's own line. One check covers the stored config and the addresses the deploy is
# given (cn_deploy_config.py --check), so the line names both; which of the two it was is
# said by the check itself, in the line before, and asserted with it.
_CONFIG_REFUSAL = "Refusing to deploy: /coa3/config or the addresses do not fit the identity stack"
_CONFIG_PROBLEM = "cn-deploy-config: /coa3/config does not fit coa3-dev-identity: "
_ADDRESS_PROBLEM = "cn-deploy-config: coa3-dev-identity would be moved: "


@pytest.mark.parametrize("phase", [(), ("--phase", "2")])
def test_a_stored_issuer_the_identity_stack_no_longer_serves_stops_the_deploy(
    tmp_path: Path, phase: tuple[str, ...]
) -> None:
    result, calls = _deploy(tmp_path, _CHINA, _ALL, *phase, FAKE_STORED_ISSUER=_OLD, FAKE_IDENTITY_ISSUER=_NEW)

    assert result.returncode == 1
    assert _OLD in result.stderr and _NEW in result.stderr
    assert _CONFIG_REFUSAL in result.stderr
    # The cause is the stored config, and is reported as that, not as a moved address.
    assert f"{_CONFIG_PROBLEM}the stored issuer is {_OLD}, the identity stack's is {_NEW}" in result.stderr
    assert _ADDRESS_PROBLEM not in result.stderr
    # Before the preflight, the build and the synth.
    assert calls == []


def test_a_stored_issuer_with_no_identity_stack_stops_an_unphased_deploy(tmp_path: Path) -> None:
    result, calls = _deploy(tmp_path, _CHINA, _ALL, FAKE_STORED_ISSUER=_OLD)

    assert result.returncode == 1
    assert "no identity stack" in result.stderr and _CONFIG_REFUSAL in result.stderr
    assert f"{_CONFIG_PROBLEM}the stored issuer is {_OLD}, but there is no identity stack" in result.stderr
    assert calls == []


@pytest.mark.parametrize("phase", [(), ("--phase", "2")])
def test_an_address_other_than_the_identity_stacks_stops_the_deploy_and_is_reported_as_that(
    tmp_path: Path, phase: tuple[str, ...]
) -> None:
    """The config and the stack agree; the deploy is given another environment's entry address."""
    result, calls = _deploy(
        tmp_path,
        _CHINA,
        _ALL,
        *phase,
        FAKE_STORED_ISSUER=_OLD,
        FAKE_IDENTITY_ISSUER=_OLD,
        SCL_ENTRY_IP_ADDRESS="198.51.100.7",
    )

    assert result.returncode == 1
    assert _CONFIG_REFUSAL in result.stderr
    assert f"{_ADDRESS_PROBLEM}this deploy is told the entry's address is 198.51.100.7" in result.stderr
    assert _CONFIG_PROBLEM not in result.stderr
    assert calls == []


def test_a_matching_config_lets_phase_two_deploy(tmp_path: Path) -> None:
    result, calls = _deploy(tmp_path, _CHINA, _ALL, "--phase", "2", FAKE_STORED_ISSUER=_OLD, FAKE_IDENTITY_ISSUER=_OLD)

    assert result.returncode == 0, result.stdout + result.stderr
    assert len(_cdk(calls, "deploy")) == 1


def test_phase_one_is_not_held_up_by_a_stale_config(tmp_path: Path) -> None:
    """Phase 1 is how a stale config gets repaired: it deploys the identity stack the config is rebuilt from."""
    result, calls = _deploy(
        tmp_path, _CHINA, _ALL | {"coa3-dev-eni-warm": _template()}, "--phase", "1", FAKE_STORED_ISSUER=_OLD
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert len(_cdk(calls, "deploy")) == 1


def test_a_config_check_that_cannot_run_stops_the_deploy(tmp_path: Path) -> None:
    result, calls = _deploy(
        tmp_path, _CHINA, _ALL, python3_exit=127, FAKE_STORED_ISSUER=_OLD, FAKE_IDENTITY_ISSUER=_OLD
    )

    assert result.returncode == 1
    assert _CONFIG_REFUSAL in result.stderr
    assert calls == []


def test_an_address_check_that_cannot_run_stops_phase_one(tmp_path: Path) -> None:
    """Phase 1 skips the stored config, not the addresses: it is the phase that deploys the identity stack."""
    result, calls = _deploy(
        tmp_path,
        _CHINA,
        _ALL | {"coa3-dev-eni-warm": _template()},
        "--phase",
        "1",
        python3_exit=127,
        FAKE_STORED_ISSUER=_OLD,
        FAKE_IDENTITY_ISSUER=_OLD,
    )

    assert result.returncode == 1
    assert "Refusing to deploy phase 1: it would move the identity stack to other addresses, or the check" in (
        result.stderr
    )
    assert calls == []


# ── deploy-serve.sh ───────────────────────────────────────────────────────
# `make deploy-serve` deploys the serve stack alone; it runs the same check on the
# stack it is about to deploy.

_FAKE_AWS_SERVE = """#!/bin/bash
printf '%s\\n' "$*" >> "$FAKE_AWS_LOG"
case "$1 $2" in
  "sts get-caller-identity") echo 123456789012 ;;
  "configure get") exit 1 ;;
  "ssm get-parameter")
    [ -n "${FAKE_STORED_ISSUER:-}" ] || { echo "An error occurred (ParameterNotFound)" >&2; exit 254; }
    echo "{\\"oidcSettings\\":{\\"issuerUrl\\":\\"$FAKE_STORED_ISSUER\\",\\"jwksUri\\":\\"http://idp:8081/certs\\",\\"clientId\\":\\"coa-console\\",\\"mcpClientId\\":\\"coa-mcp-cli\\"}}" ;;
  "cloudformation describe-stacks")
    case "$*" in
      *-identity*) echo "Stack with id coa3-dev-identity does not exist" >&2; exit 254 ;;
      *-integ-test-databases*) exit 254 ;;
      *) echo runtime-arn ;;
    esac ;;
  "bedrock-agentcore-control get-agent-runtime") echo READY ;;
  *) echo "" ;;
esac
exit 0
"""


def _deploy_serve(
    tmp_path: Path,
    region: str,
    stacks: dict[str, dict[str, Any]],
    *,
    blockers_exit: int | None = None,
    fake_docker: bool = False,
    **overrides: str,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    scripts = tmp_path / "repo" / "scripts"
    (scripts / "lib").mkdir(parents=True)
    for name in ("deploy-serve.sh", "cn_deploy_blockers.py", "cn_image_context_check.py", "cn_deploy_config.py"):
        shutil.copy(_SCRIPTS / name, scripts / name)
    for lib in _LIBS:
        shutil.copy(_SCRIPTS / "lib" / lib, scripts / "lib" / lib)
    copy_guard(scripts / "lib")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("pnpm", _FAKE_PNPM), ("aws", _FAKE_AWS_SERVE)):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    _stub_python3(bin_dir, every_check=None, blocker_check=blockers_exit)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SCL_", "AWS_", "CDK_"))}
    env.update(
        {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(tmp_path),
            # The deployment is named and the copy is a release checkout (deploy_fixtures.py).
            "SCL_PREFIX": PREFIX,
            "SCL_EXPECT_COMMIT": release_commit(tmp_path / "repo"),
            "AWS_REGION": region,
            "FAKE_AWS_LOG": str(tmp_path / "aws.log"),
            "CALL_LOG": str(tmp_path / "calls.log"),
            "FAKE_CDK_OUT": str(_cdk_out(tmp_path / "fixture", stacks)),
            "SKIP_BUILD": "1",
            **overrides,
        }
    )
    if fake_docker:
        # Records the image build and push instead of running them. `login` reads its
        # password from the pipe, as docker does: exiting without reading it lets the
        # writer die of SIGPIPE now and then, and `pipefail` turns that into exit 141.
        (bin_dir / "docker").write_text(
            '#!/bin/bash\necho "docker $*" >> "$CALL_LOG"\n[ "$1" = login ] && cat >/dev/null\nexit 0\n'
        )
        (bin_dir / "docker").chmod(0o755)
    result = subprocess.run(
        ["bash", str(scripts / "deploy-serve.sh"), "dev"], env=env, capture_output=True, text=True, check=False
    )
    log = tmp_path / "calls.log"
    return result, log.read_text().splitlines() if log.exists() else []


def test_deploy_serve_deploys_a_serve_stack_without_blockers(tmp_path: Path) -> None:
    result, calls = _deploy_serve(tmp_path, _CHINA, {"coa3-dev-serve": _template()})

    assert result.returncode == 0, result.stdout + result.stderr
    (synth,) = _cdk(calls, "synth")
    (deploy,) = _cdk(calls, "deploy")
    assert calls.index(synth) < calls.index(deploy)
    assert "cdk deploy coa3-dev-serve --exclusively" in deploy
    # The check reads what the same settings synthesize.
    assert "--context env=dev" in synth and "--context context_manager_image_uri=" in synth


def test_deploy_serve_refuses_a_blocked_serve_stack(tmp_path: Path) -> None:
    stacks = {"coa3-dev-serve": _template(("LlmGateway", "no gateway")), "coa3-dev-network": _template()}
    result, calls = _deploy_serve(tmp_path, _CHINA, stacks)

    assert result.returncode == 1
    assert "coa3-dev-serve: NOT DEPLOYABLE (LlmGateway): no gateway" in result.stderr
    assert "Refusing to deploy: the serve stack is not deployable yet" in result.stderr
    assert _cdk(calls, "deploy") == []


def test_deploy_serve_is_not_held_up_by_a_blocker_on_another_stack(tmp_path: Path) -> None:
    stacks = {"coa3-dev-serve": _template(), "coa3-dev-api": _template(("EntryApiAuth", "not wired yet"))}
    result, calls = _deploy_serve(tmp_path, _CHINA, stacks)

    assert result.returncode == 0, result.stdout + result.stderr
    assert len(_cdk(calls, "deploy")) == 1


def test_deploy_serve_refuses_when_the_serve_template_is_missing(tmp_path: Path) -> None:
    """Exit 2 of the check."""
    result, calls = _deploy_serve(tmp_path, _CHINA, {"coa3-dev-network": _template()})

    assert result.returncode == 1
    assert f"{_NOT_CHECKED} (exit 2)" in result.stderr
    assert _cdk(calls, "deploy") == []


@pytest.mark.parametrize("code", [127, 3])
def test_deploy_serve_refuses_when_the_check_cannot_run(tmp_path: Path, code: int) -> None:
    result, calls = _deploy_serve(tmp_path, _CHINA, {"coa3-dev-serve": _template()}, blockers_exit=code)

    assert result.returncode == 1
    assert f"{_NOT_CHECKED} (exit {code})" in result.stderr
    assert _cdk(calls, "deploy") == []


def test_deploy_serve_validates_the_switches_before_anything_else(tmp_path: Path) -> None:
    result, calls = _deploy_serve(tmp_path, _CHINA, {"coa3-dev-serve": _template()}, SCL_QUERY_TRACE_HISTORY="perhaps")

    assert result.returncode == 1
    assert "query_trace_history (SCL_QUERY_TRACE_HISTORY) must be true or false" in result.stderr
    assert calls == []


def test_deploy_serve_refuses_a_stored_issuer_the_identity_stack_does_not_serve(tmp_path: Path) -> None:
    result, calls = _deploy_serve(
        tmp_path, _CHINA, {"coa3-dev-serve": _template()}, FAKE_STORED_ISSUER="https://203.0.113.10:8443/idp/realms/coa"
    )

    assert result.returncode == 1
    assert _CONFIG_REFUSAL in result.stderr
    assert f"{_CONFIG_PROBLEM}the stored issuer is https://203.0.113.10:8443/idp/realms/coa, but there is no" in (
        result.stderr
    )
    assert calls == []


def test_deploy_serve_refuses_a_blocked_stack_before_anything_is_built_or_pushed(tmp_path: Path) -> None:
    """The check runs before the repository and the image exist."""
    stacks = {"coa3-dev-serve": _template(("LlmGateway", "no gateway"))}
    result, calls = _deploy_serve(tmp_path, _CHINA, stacks, fake_docker=True, SKIP_BUILD="0")

    assert result.returncode == 1
    assert "Refusing to deploy: the serve stack is not deployable yet" in result.stderr
    assert not [c for c in calls if c.startswith("docker ")]
    assert not [c for c in (tmp_path / "aws.log").read_text().splitlines() if c.startswith("ecr ")]


def test_deploy_serve_builds_only_after_the_check_passed(tmp_path: Path) -> None:
    result, calls = _deploy_serve(tmp_path, _CHINA, {"coa3-dev-serve": _template()}, fake_docker=True, SKIP_BUILD="0")

    assert result.returncode == 0, result.stdout + result.stderr
    (synth,) = _cdk(calls, "synth")
    (deploy,) = _cdk(calls, "deploy")
    pushes = [c for c in calls if c.startswith("docker buildx build")]
    assert len(pushes) == 1
    assert calls.index(synth) < calls.index(pushes[0]) < calls.index(deploy)
    assert any(c.startswith("ecr ") for c in (tmp_path / "aws.log").read_text().splitlines())


def test_deploy_serve_passes_a_package_mirror_to_its_image_build_as_build_arguments(tmp_path: Path) -> None:
    """deploy-serve.sh builds the context-manager image itself, outside the CDK image assets."""
    plain_dir = tmp_path / "plain"
    plain_dir.mkdir()
    result, calls = _deploy_serve(plain_dir, _CHINA, {"coa3-dev-serve": _template()}, fake_docker=True, SKIP_BUILD="0")
    assert result.returncode == 0, result.stdout + result.stderr
    (build,) = [c for c in calls if c.startswith("docker buildx build")]
    assert "-f packages/context-manager/Dockerfile -t " in build
    assert "--build-arg" not in build

    mirror_dir = tmp_path / "mirror"
    mirror_dir.mkdir()
    mirror = "https://pypi.cn.example/simple"
    result, calls = _deploy_serve(
        mirror_dir,
        _CHINA,
        {"coa3-dev-serve": _template()},
        fake_docker=True,
        SKIP_BUILD="0",
        SCL_IMAGE_PIP_INDEX_URL=mirror,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    (build,) = [c for c in calls if c.startswith("docker buildx build")]
    # The same Dockerfile, with the mirror as the arguments it declares.
    assert (
        "-f packages/context-manager/Dockerfile "
        f"--build-arg PIP_INDEX_URL={mirror} --build-arg UV_DEFAULT_INDEX={mirror} -t "
    ) in build
    # The synth that precedes the build is told the same.
    (synth,) = _cdk(calls, "synth")
    assert f"--context image_pip_index_url={mirror}" in synth
