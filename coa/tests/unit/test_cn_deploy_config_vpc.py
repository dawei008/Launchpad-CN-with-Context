# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A deployed environment keeps getting its VPC the way it was deployed with.

An environment is deployed into a VPC it is handed by ID (``SCL_VPC_ID`` and the variables that
describe the VPC); the network stack then creates no network resource. One whose network stack
owns its VPC is deployed without ``SCL_VPC_ID``. Which of the two a deployed environment is, is
a fact of its network stack: whether its resources include an ``AWS::EC2::VPC``.

A deploy of the other kind would be accepted by synth and by CloudFormation's change set:
without the variable CloudFormation creates a second VPC and replaces every security group,
with it it deletes the VPC the environment runs in. ``cn_deploy_config.py --check`` and
``--check-addresses``, which ``deploy.sh`` runs before every phase, refuse it first.

``_aws`` is replaced by a stand-in; nothing reaches AWS.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "cn_deploy_config.py"
_spec = importlib.util.spec_from_file_location("cn_deploy_config_vpc", _SCRIPT)
assert _spec is not None and _spec.loader is not None
config = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(config)

_DONE = "CREATE_COMPLETE"
# A network stack that owns its VPC, and one deployed into a VPC it was handed.
_OWNS = [
    ("AWS::EC2::VPC", _DONE),
    ("AWS::EC2::Subnet", _DONE),
    ("AWS::EC2::NatGateway", _DONE),
    ("AWS::EC2::SecurityGroup", "UPDATE_COMPLETE"),
]
_HANDED = [("AWS::EC2::SecurityGroup", _DONE), ("AWS::ServiceDiscovery::PrivateDnsNamespace", _DONE)]
_VPC = "vpc-0123456789abcdef0"


@pytest.mark.parametrize(
    ("resources", "vpc_id", "refused"),
    [
        (None, "", False),  # no network stack yet: a first deployment
        (None, _VPC, False),
        (_OWNS, "", False),
        (_OWNS, _VPC, True),
        (_HANDED, _VPC, False),
        (_HANDED, "", True),
        # A first deployment that failed and was rolled back left a stack with nothing in it.
        ([("AWS::EC2::VPC", "DELETE_COMPLETE"), ("AWS::EC2::SecurityGroup", "DELETE_COMPLETE")], _VPC, False),
        ([("AWS::EC2::SecurityGroup", "DELETE_COMPLETE")], "", False),
        ([], "", False),
        # The VPC is there in every state but the two in which it is not.
        ([("AWS::EC2::VPC", "UPDATE_COMPLETE")], _VPC, True),
        ([("AWS::EC2::VPC", "DELETE_FAILED")], _VPC, True),
        ([("AWS::EC2::VPC", "CREATE_FAILED"), ("AWS::EC2::SecurityGroup", _DONE)], _VPC, False),
    ],
)
def test_an_environment_keeps_the_way_it_gets_its_vpc(
    resources: list[tuple[str, str]] | None, vpc_id: str, refused: bool
) -> None:
    problem = config.vpc_ownership_problem(resources, vpc_id)
    assert (problem is not None) == refused, problem


def test_each_direction_says_what_this_deploy_names_and_what_is_deployed() -> None:
    given = config.vpc_ownership_problem(_OWNS, _VPC)
    assert given is not None
    assert f"SCL_VPC_ID={_VPC}" in given and "owns the VPC" in given
    missing = config.vpc_ownership_problem(_HANDED, "")
    assert missing is not None
    assert "SCL_VPC_ID is not set" in missing and "a VPC it does not own" in missing


# ── the command ──────────────────────────────────────────────────────────────────────────────────────


class Aws:
    """A stand-in for ``aws``: the network stack's resources, an identity stack that is not there yet."""

    def __init__(self, resources: list[tuple[str, str]] | None, *, denied: bool = False) -> None:
        self.resources = resources
        self.denied = denied
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        self.calls.append(arguments)
        if arguments[:2] == ("cloudformation", "list-stack-resources"):
            if self.denied:
                return subprocess.CompletedProcess(arguments, 254, "", "An error occurred (AccessDenied)")
            if self.resources is None:
                return subprocess.CompletedProcess(arguments, 254, "", "Stack with id x does not exist")
            return subprocess.CompletedProcess(arguments, 0, json.dumps([list(row) for row in self.resources]), "")
        if arguments[:2] == ("cloudformation", "describe-stacks"):
            return subprocess.CompletedProcess(arguments, 254, "", "Stack with id x does not exist")
        if arguments[:2] == ("ssm", "get-parameter"):
            return subprocess.CompletedProcess(arguments, 254, "", "An error occurred (ParameterNotFound)")
        return subprocess.CompletedProcess(arguments, 0, "{}", "")


def _run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], aws: Aws, mode: str, *, vpc_id: str | None
) -> tuple[int, str, str]:
    monkeypatch.setattr(config, "_aws", aws)
    for variable in ("SCL_IDENTITY_PROVIDER", "SCL_VPC_ID"):
        monkeypatch.delenv(variable, raising=False)
    if vpc_id is not None:
        monkeypatch.setenv("SCL_VPC_ID", vpc_id)
    # The option's default is read when the parser is built, so the module is asked afresh.
    status = config.main(["--prefix", "coa3", "--env", "v3", "--region", "cn-northwest-1", mode])
    captured = capsys.readouterr()
    return status, captured.out, captured.err


_MODES = ["--check", "--check-addresses"]


@pytest.mark.parametrize("mode", _MODES)
def test_a_vpc_id_is_refused_for_an_environment_whose_network_stack_owns_its_vpc(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: str
) -> None:
    aws = Aws(_OWNS)
    status, _, err = _run(monkeypatch, capsys, aws, mode, vpc_id=_VPC)
    assert status == 1
    assert "coa3-v3-network would get another VPC" in err
    assert f"SCL_VPC_ID={_VPC}" in err and "owns the VPC this environment runs in" in err
    # What each kind of environment is deployed with.
    assert "is deployed without SCL_VPC_ID" in err and "SCL_VPC_CIDR it was created with" in err
    assert "would delete that VPC" in err
    # Refused on the first read: nothing else is asked.
    assert [call[:2] for call in aws.calls] == [("cloudformation", "list-stack-resources")]
    assert aws.calls[0][aws.calls[0].index("--stack-name") + 1] == "coa3-v3-network"


@pytest.mark.parametrize("mode", _MODES)
@pytest.mark.parametrize("vpc_id", [None, "", "  "])
def test_a_deploy_without_the_vpc_id_is_refused_for_an_environment_in_a_vpc_it_was_handed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: str, vpc_id: str | None
) -> None:
    status, _, err = _run(monkeypatch, capsys, Aws(_HANDED), mode, vpc_id=vpc_id)
    assert status == 1
    assert "coa3-v3-network would get another VPC" in err
    assert "SCL_VPC_ID is not set" in err and "a VPC it does not own" in err
    assert "would create a second VPC and replace every security group" in err
    for variable in (
        "SCL_VPC_CIDR_BLOCK",
        "SCL_VPC_AZS",
        "SCL_VPC_PUBLIC_SUBNET_IDS",
        "SCL_VPC_PRIVATE_SUBNET_IDS",
        "SCL_EXECUTE_API_VPC_ENDPOINT_ID",
    ):
        assert variable in err


@pytest.mark.parametrize("mode", _MODES)
@pytest.mark.parametrize(
    ("resources", "vpc_id"),
    [(None, None), (None, _VPC), (_OWNS, None), (_HANDED, _VPC)],
    ids=["first deploy, own VPC", "first deploy, handed a VPC", "owns its VPC", "handed a VPC"],
)
def test_a_first_deployment_and_one_of_the_same_kind_are_not_stopped(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
    resources: list[tuple[str, str]] | None,
    vpc_id: str | None,
) -> None:
    aws = Aws(resources)
    status, _, err = _run(monkeypatch, capsys, aws, mode, vpc_id=vpc_id)
    assert status == 0, err
    assert "another VPC" not in err
    # The check went on to its other comparisons.
    assert ("cloudformation", "describe-stacks") in [call[:2] for call in aws.calls]


@pytest.mark.parametrize("mode", _MODES)
def test_a_network_stack_that_cannot_be_read_stops_the_deploy(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: str
) -> None:
    status, _, err = _run(monkeypatch, capsys, Aws(_HANDED, denied=True), mode, vpc_id=_VPC)
    assert status == 1
    assert "cannot read the resources of coa3-v3-network in cn-northwest-1" in err and "AccessDenied" in err


def test_writing_the_config_does_not_ask_about_the_network(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Only a check precedes a deploy; building the config deploys nothing."""
    aws = Aws(_OWNS)
    monkeypatch.setattr(config, "_aws", aws)
    monkeypatch.setenv("SCL_VPC_ID", _VPC)
    monkeypatch.delenv("SCL_IDENTITY_PROVIDER", raising=False)
    config.main(["--prefix", "coa3", "--env", "v3", "--region", "cn-northwest-1"])
    capsys.readouterr()
    assert ("cloudformation", "list-stack-resources") not in [call[:2] for call in aws.calls]
