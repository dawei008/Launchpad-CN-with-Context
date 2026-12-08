"""scripts/delete_console_nlb.py — deletes one environment's console NLB stack only.

Hermetic: the CloudFormation client is a recording stub, and a refused run must not
even build an AWS session.
    cd backend && uv run pytest ../scripts/tests/test_delete_console_nlb.py -q
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

LAUNCHPAD = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(LAUNCHPAD))

from scripts import delete_console_nlb as script  # noqa: E402

STACK = "launchpad-cn-console-nlb-v3"
STACK_ID = "arn:aws-cn:cloudformation:cn-northwest-1:111122223333:stack/" + STACK + "/abc"
NLB_OUTPUTS = {
    "NlbDnsName": "nlb.example.invalid", "TargetGroupArn": "tg", "EipAllocationId": "eipalloc-1",
    "StaticIp": "203.0.113.20", "ConsoleUrl": "https://203.0.113.20:8443",
}


class StubCfn:
    def __init__(self, stacks: dict[str, dict]):
        self.stacks = stacks
        self.calls: list[tuple[str, dict]] = []

    def describe_stacks(self, StackName):  # noqa: N803
        self.calls.append(("describe_stacks", {"StackName": StackName}))
        if StackName not in self.stacks:
            raise ClientError({"Error": {
                "Code": "ValidationError", "Message": f"Stack {StackName} does not exist",
            }}, "DescribeStacks")
        return {"Stacks": [self.stacks[StackName]]}

    def delete_stack(self, **kwargs):
        self.calls.append(("delete_stack", kwargs))

    def get_waiter(self, name):
        calls = self.calls

        class _Waiter:
            def wait(self, **kwargs):
                calls.append((f"wait:{name}", kwargs))

        return _Waiter()

    def ops(self) -> list[str]:
        return [name for name, _ in self.calls]


def _stack(name: str, outputs: dict[str, str]) -> dict:
    return {
        "StackName": name, "StackId": STACK_ID.replace(STACK, name),
        "StackStatus": "CREATE_COMPLETE",
        "Outputs": [{"OutputKey": k, "OutputValue": v} for k, v in outputs.items()],
    }


@pytest.fixture
def no_session(monkeypatch):
    monkeypatch.setattr(script.boto3, "Session",
                        lambda **_: pytest.fail("AWS session built for a refused run"))


@pytest.mark.parametrize("argv", [
    [], ["--env", "v3"], ["--stack-name", STACK], ["--yes"],
])
def test_env_and_stack_name_are_both_required(no_session, argv, capsys):
    with pytest.raises(SystemExit) as refused:
        script.main(argv)
    assert refused.value.code == 2
    assert "required" in capsys.readouterr().err


@pytest.mark.parametrize("argv,reason", [
    (["--env", "", "--stack-name", "launchpad-cn-console-nlb"], "--env is empty"),
    (["--env", "default", "--stack-name", "x-default"], "frozen environment"),
    (["--env", "kb", "--stack-name", "launchpad-cn-console-nlb-kb"], "reserved"),
    (["--env", "v3", "--stack-name", "launchpad-cn-console-nlb"], "no named environment owns it"),
    (["--env", "nlb", "--stack-name", "launchpad-cn-console-nlb"], "no named environment owns it"),
    (["--env", "v3", "--stack-name", "launchpad-cn-ec2"], "no named environment owns it"),
    (["--env", "v3", "--stack-name", "launchpad-cn-console-nlb-n1"], "must end in '-v3'"),
    (["--env", "v3", "--stack-name", ""], "--stack-name is empty"),
])
@pytest.mark.parametrize("confirm", [[], ["--yes"]])
def test_a_frozen_or_foreign_target_is_refused_before_any_aws_session(
    no_session, capsys, argv, reason, confirm,
):
    assert script.main([*argv, *confirm]) == 2
    err = capsys.readouterr().err
    assert "delete refused" in err and reason in err


def test_the_default_is_a_dry_run(capsys):
    cfn = StubCfn({STACK: _stack(STACK, NLB_OUTPUTS)})
    assert script.run(cfn, STACK, confirmed=False) == 0
    assert cfn.ops() == ["describe_stacks"]
    out = capsys.readouterr().out
    assert "dry run — nothing deleted" in out
    assert STACK in out and "eipalloc-1" in out and "keeps" in out


def test_yes_deletes_exactly_the_stack_that_was_shown_and_waits(capsys):
    cfn = StubCfn({STACK: _stack(STACK, NLB_OUTPUTS)})
    assert script.run(cfn, STACK, confirmed=True) == 0
    assert cfn.calls[1:] == [
        ("delete_stack", {"StackName": STACK_ID}),
        ("wait:stack_delete_complete", {"StackName": STACK_ID}),
    ]
    assert f"deleted {STACK}" in capsys.readouterr().out


def test_a_missing_stack_is_nothing_to_do(capsys):
    cfn = StubCfn({})
    assert script.run(cfn, STACK, confirmed=True) == 0
    assert cfn.ops() == ["describe_stacks"]
    assert "nothing to delete" in capsys.readouterr().out


@pytest.mark.parametrize("outputs", [
    {"InstanceId": "i-test", "ConsoleUrl": "https://203.0.113.21:8443"},   # a host stack
    {},
    {"NlbDnsName": "nlb.example.invalid"},
])
def test_a_stack_that_is_not_a_console_nlb_stack_is_never_deleted(monkeypatch, capsys, outputs):
    """`launchpad-cn-ec2-v3` ends in `-v3` as well: the suffix alone does not make a stack
    an NLB stack."""
    host = "launchpad-cn-ec2-v3"
    cfn = StubCfn({host: _stack(host, outputs)})
    monkeypatch.setattr(script.boto3, "Session",
                        lambda **_: type("S", (), {"client": lambda self, name: cfn})())
    assert script.main(["--env", "v3", "--stack-name", host, "--yes"]) == 2
    assert cfn.ops() == ["describe_stacks"]
    assert "is not a console NLB stack" in capsys.readouterr().err


def test_main_passes_region_and_profile_and_stays_dry_without_yes(monkeypatch, capsys):
    cfn = StubCfn({STACK: _stack(STACK, NLB_OUTPUTS)})
    seen = {}

    def session(**kwargs):
        seen.update(kwargs)
        return type("S", (), {"client": lambda self, name: cfn})()

    monkeypatch.setattr(script.boto3, "Session", session)
    assert script.main(["--env", "v3", "--stack-name", STACK]) == 0
    assert seen == {"profile_name": None, "region_name": "cn-northwest-1"}
    assert cfn.ops() == ["describe_stacks"]
