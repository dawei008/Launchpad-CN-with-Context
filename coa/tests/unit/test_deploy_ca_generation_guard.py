# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Renewing the entry's certificates is a deploy variable; replacing the authority needs a confirmation.

Two generations, both labels of the operator's choosing (``1`` when unset):

* ``SCL_ENTRY_CERTIFICATE_GENERATION``: a changed value issues the two server certificates
  again from the same authority. Nothing asks for a confirmation: clients keep their CA.
* ``SCL_ENTRY_CA_GENERATION``: a changed value replaces the authority, and every client
  must import the new CA certificate. ``deploy.sh`` compares it with the generation the
  identity stack is deployed with (``cn_deploy_config.py``) and refuses a difference
  unless ``SCL_ENTRY_CA_REPLACE_CONFIRM`` names the generation asked for - before anything
  is built, synthesized or deployed. That covers the variables file that lost its line
  (no value means ``1``, which would take a replaced authority back).

``scripts/lib/cdk-context.sh`` forwards the two generations as context; the confirmation
is not context. A fake ``aws`` answers the one stack read; nothing reaches AWS.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

pytestmark = pytest.mark.unit

_HERE = Path(__file__).resolve().parent


def _sibling(name: str) -> ModuleType:
    """A sibling test module, for its harness (this directory is not a package)."""
    spec = importlib.util.spec_from_file_location(f"_ca_guard_{name}", _HERE / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_config_tests = _sibling("test_cn_deploy_config")
_address_guard = _sibling("test_deploy_address_guard")
config = _config_tests.config

_GIVEN = _address_guard._GIVEN
_OUTPUTS = _address_guard._OUTPUTS  # a stack without the generation output
_CHINA = _address_guard._CHINA
_VARIABLE = "SCL_ENTRY_CA_GENERATION"
_CONFIRM = "SCL_ENTRY_CA_REPLACE_CONFIRM"


def _deployed(generation: str | None) -> dict[str, str]:
    return {**_OUTPUTS, **({"EntryCaGeneration": generation} if generation is not None else {})}


# ── the rule ─────────────────────────────────────────────────────────────────


def test_the_names_are_the_ones_the_stack_and_the_context_file_use() -> None:
    assert (config.CA_GENERATION_VARIABLE, config.CA_REPLACE_CONFIRM_VARIABLE) == (_VARIABLE, _CONFIRM)
    repository = _HERE.parents[1]
    stack = (repository / "infra" / "lib" / "stacks" / "foundation" / "identity-stack.ts").read_text()
    assert f'"{config.CA_GENERATION_OUTPUT}"' in stack and '"entry_ca_generation"' in stack
    certificate = (repository / "infra" / "lib" / "constructs" / "cn" / "entry" / "entry-certificate.ts").read_text()
    assert f'DEFAULT_CERTIFICATE_GENERATION = "{config.FIRST_GENERATION}"' in certificate
    context = (repository / "scripts" / "lib" / "cdk-context.sh").read_text()
    assert f'"entry_ca_generation=${_VARIABLE}"' in context
    # The confirmation is the deploy script's question, not a property of the stack.
    assert _CONFIRM not in stack and f"${_CONFIRM}" not in context and f"${{{_CONFIRM}" not in context


@pytest.mark.parametrize(
    ("deployed", "given"),
    [
        ("1", {}),
        ("1", {_VARIABLE: "1"}),
        ("1", {_VARIABLE: "  "}),
        (None, {}),  # a stack without the output has the first generation
        (None, {_VARIABLE: "1"}),
        ("2", {_VARIABLE: "2"}),
        ("2", {_VARIABLE: " 2 "}),
        ("2027-11", {_VARIABLE: "2027-11", _CONFIRM: "something else"}),  # nothing to confirm
    ],
)
def test_a_deploy_with_the_deployed_generation_keeps_the_authority(deployed: str | None, given: dict[str, str]) -> None:
    assert config.authority_problem(_deployed(deployed), given) is None


def test_a_first_deployment_creates_the_authority_whatever_its_generation() -> None:
    assert config.authority_problem(None, {}) is None
    assert config.authority_problem(None, {_VARIABLE: "7"}) is None


@pytest.mark.parametrize(
    ("deployed", "given", "wanted"),
    [
        ("1", {_VARIABLE: "2"}, "2"),  # a replacement nobody confirmed
        (None, {_VARIABLE: "2"}, "2"),
        ("2", {}, "1"),  # the variables file lost its line: back to the first authority
        ("2", {_VARIABLE: "1"}, "1"),  # going back is a replacement too
        ("2", {_VARIABLE: "3", _CONFIRM: "2"}, "3"),  # the confirmation of the last replacement
        ("1", {_VARIABLE: "2", _CONFIRM: "yes"}, "2"),
        ("1", {_VARIABLE: "2", _CONFIRM: "1"}, "2"),
    ],
)
def test_another_generation_is_refused_without_a_confirmation_that_names_it(
    deployed: str | None, given: dict[str, str], wanted: str
) -> None:
    problem = config.authority_problem(_deployed(deployed), given)
    assert problem is not None
    assert f"generation {wanted} of the entry's certificate authority" in problem
    assert f"deployed with generation {deployed or '1'}" in problem
    assert config.authority_generations(_deployed(deployed), given) == (deployed or "1", wanted)


def test_a_value_that_is_not_given_is_said_to_be_the_default() -> None:
    problem = config.authority_problem(_deployed("2"), {})
    assert problem is not None and f"no {_VARIABLE}, which means generation 1" in problem


@pytest.mark.parametrize(
    ("deployed", "given"),
    [
        ("1", {_VARIABLE: "2", _CONFIRM: "2"}),
        ("1", {_VARIABLE: "2", _CONFIRM: " 2 "}),
        ("2", {_VARIABLE: "1", _CONFIRM: "1"}),
        ("2", {_CONFIRM: "1"}),  # back to the first one, said so
    ],
)
def test_the_confirmation_is_the_generation_asked_for(deployed: str, given: dict[str, str]) -> None:
    assert config.authority_problem(_deployed(deployed), given) is None


# ── the command ──────────────────────────────────────────────────────────────


def _command(
    tmp_path: Path, mode: str, *, deployed: str | None, stack_exists: bool = True, **variables: str
) -> subprocess.CompletedProcess[str]:
    bin_dir = _config_tests._fake_aws(
        tmp_path,
        existing=_config_tests.json.dumps(_config_tests._STORED),
        outputs={**_config_tests._OUTPUTS, **({"EntryCaGeneration": deployed} if deployed is not None else {})},
        stack_exists=stack_exists,
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SCL_", "AWS_"))}
    env.update(
        {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "AWS_REGION": "cn-northwest-1",
            "FAKE_AWS_LOG": str(tmp_path / "aws.log"),
            **_config_tests._GIVEN,
            **variables,
        }
    )
    return subprocess.run(
        [sys.executable, str(_config_tests._SCRIPT), *_config_tests._TARGET, mode],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize("mode", ["--check-addresses", "--check"])
def test_both_checks_refuse_an_unconfirmed_replacement_and_say_what_it_costs(tmp_path: Path, mode: str) -> None:
    result = _command(tmp_path, mode, deployed="1", **{_VARIABLE: "2"})

    assert result.returncode == 1
    said = result.stderr
    assert "coa3-v3-identity would get another certificate authority" in said
    # what breaks, the cheaper thing that was probably meant, how to keep and how to go on
    for expected in (
        "every browser warns",
        "import",
        "MCP clients",
        "the Launchpad host can neither sign anybody in nor reach COA's pages",
        "SCL_ENTRY_CERTIFICATE_GENERATION",
        f"To keep the authority, deploy with {_VARIABLE}=1",
        f"deploy with {_VARIABLE}=2 and {_CONFIRM}=2",
    ):
        assert expected in said, expected
    writes = [c for c in (tmp_path / "aws.log").read_text().splitlines() if " put-" in c or " update-" in c]
    assert writes == []


@pytest.mark.parametrize("mode", ["--check-addresses", "--check"])
def test_both_checks_pass_a_confirmed_replacement_and_an_unchanged_generation(tmp_path: Path, mode: str) -> None:
    (tmp_path / "confirmed").mkdir()
    confirmed = _command(tmp_path / "confirmed", mode, deployed="1", **{_VARIABLE: "2", _CONFIRM: "2"})
    assert confirmed.returncode == 0, confirmed.stderr
    (tmp_path / "same").mkdir()
    same = _command(tmp_path / "same", mode, deployed="2", **{_VARIABLE: "2"})
    assert same.returncode == 0, same.stderr
    (tmp_path / "left-over").mkdir()
    left_over = _command(tmp_path / "left-over", mode, deployed="2", **{_VARIABLE: "2", _CONFIRM: "2"})
    assert left_over.returncode == 0, left_over.stderr  # the two lines may stay in the variables file


def test_a_variables_file_that_lost_the_line_is_refused(tmp_path: Path) -> None:
    result = _command(tmp_path, "--check-addresses", deployed="2")
    assert result.returncode == 1
    assert f"no {_VARIABLE}, which means generation 1" in result.stderr
    assert f"To keep the authority, deploy with {_VARIABLE}=2" in result.stderr


def test_the_server_certificates_generation_is_nobodys_business_here(tmp_path: Path) -> None:
    result = _command(tmp_path, "--check-addresses", deployed="1", SCL_ENTRY_CERTIFICATE_GENERATION="2027-11")
    assert result.returncode == 0, result.stderr


def test_before_the_first_deployment_any_generation_passes(tmp_path: Path) -> None:
    result = _command(tmp_path, "--check-addresses", deployed=None, stack_exists=False, **{_VARIABLE: "5"})
    assert result.returncode == 0, result.stderr


# ── deploy.sh ────────────────────────────────────────────────────────────────


def test_deploy_refuses_an_unconfirmed_replacement_before_anything_is_synthesized(tmp_path: Path) -> None:
    result, calls, aws_calls = _address_guard._deploy(
        tmp_path, _CHINA, "--phase", "1", deployed=_deployed("1"), **_GIVEN, **{_VARIABLE: "2"}
    )

    assert result.returncode != 0
    assert "would get another certificate authority" in result.stderr
    assert not [c for c in calls if " cdk " in f" {c} "]
    assert _address_guard._no_write(aws_calls)


def test_deploy_hands_both_generations_to_synth_and_deploy_once_the_replacement_is_confirmed(tmp_path: Path) -> None:
    result, calls, _ = _address_guard._deploy(
        tmp_path,
        _CHINA,
        "--phase",
        "1",
        deployed=_deployed("1"),
        **_GIVEN,
        **{_VARIABLE: "2", _CONFIRM: "2", "SCL_ENTRY_CERTIFICATE_GENERATION": "2027-11"},
    )

    assert result.returncode == 0, result.stdout + result.stderr
    for command in ("synth", "deploy"):
        call = _address_guard._cdk(calls, command)
        assert "--context entry_ca_generation=2" in call
        assert "--context entry_certificate_generation=2027-11" in call
        assert "replace_confirm" not in call.lower()


def test_deploy_renews_the_server_certificates_without_any_confirmation(tmp_path: Path) -> None:
    result, calls, _ = _address_guard._deploy(
        tmp_path, _CHINA, "--phase", "1", deployed=_deployed("1"), **_GIVEN, SCL_ENTRY_CERTIFICATE_GENERATION="2"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    for command in ("synth", "deploy"):
        call = _address_guard._cdk(calls, command)
        assert "--context entry_certificate_generation=2" in call
        assert "entry_ca_generation" not in call


def test_without_either_variable_nothing_is_forwarded(tmp_path: Path) -> None:
    result, calls, _ = _address_guard._deploy(tmp_path, _CHINA, "--phase", "1", deployed=_deployed("1"), **_GIVEN)

    assert result.returncode == 0, result.stdout + result.stderr
    for command in ("synth", "deploy"):
        assert "generation" not in _address_guard._cdk(calls, command)
