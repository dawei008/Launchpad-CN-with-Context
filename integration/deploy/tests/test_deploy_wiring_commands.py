"""``up`` 和 ``upgrade`` 给接线工具拼的命令行，接线工具自己收不收。

两条命令各拼各的时，一处漏了必填的参数（比如 ``coa-wiring smoke-user-token`` 的 ``--namespace-id``），下层以退出码 2
拒绝，而照单全收的假接线工具发现不了。所以：

- 两条命令从同一处拼（``upgrade.wiring_argv``，带不带主体和数据域按子命令查 ``WIRING_NEEDS``）；
- 这张表逐个子命令对着接线工具真的解析器核对（这里）；
- 假接线工具用真的解析器读它收到的命令行，读不了就以退出码 2 拒绝（``deploy_fakes.FAKE_TOOL``）——所以别的用例里
  每一条经编排发出去的接线命令也都过了这一关。
"""

from __future__ import annotations

import argparse
import pathlib
import sys
import types
from typing import Any

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "scripts"))

from coa_wiring import cli as wiring_cli  # noqa: E402
from lpcoa_deploy import up as up_module  # noqa: E402
from lpcoa_deploy import upgrade as upgrade_module  # noqa: E402

VALUES = {
    "LPCOA_LAUNCHPAD_ENV": "v3", "LPCOA_GATEWAY_NAME": "launchpad-gw-v3", "LPCOA_TARGET_NAME": "coa", "LPCOA_IDENTITY_NAME": "launchpad",
    "LPCOA_SERVICE_RUNTIME_ARN": "arn:aws-cn:bedrock-agentcore:cn-northwest-1:111122223333:runtime/coa3_v3_mcp_svc_launchpad-AbCdEf1234",
    "LPCOA_SERVICE_PRINCIPAL": "11111111-2222-4333-8444-555555555555", "LPCOA_NAMESPACE_ID": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
}
RUN = types.SimpleNamespace(repo=pathlib.Path("/release"), value=VALUES.__getitem__)
OPTIONS = types.SimpleNamespace(location=types.SimpleNamespace(region="cn-northwest-1", coa_prefix="coa3", env="v3"), profile=None)
#: 命令行里由 ``wiring_argv`` 负责的选项；一个子命令其余的必填项由调用它的那一步自己给（``extra``）
OURS = {"--region", "--launchpad-env", "--gateway-name", "--target-name", "--runtime-arn", "--coa-prefix", "--coa-env", "--identity-name",
        "--principal", "--namespace-id", "--profile", "--ambient-credentials"}


def subcommands() -> dict[str, argparse.ArgumentParser]:
    parser = wiring_cli.build_parser()
    return dict(next(action for action in parser._actions if isinstance(action, argparse._SubParsersAction)).choices)


def option(sub: argparse.ArgumentParser, flag: str) -> argparse.Action | None:
    return next((action for action in sub._actions if flag in action.option_strings), None)


def must_be_given(sub: argparse.ArgumentParser, flag: str) -> bool:
    """这个子命令不带 ``flag`` 就不收：它是必填的，或者在一组“必须给其中之一”的选项里（set-namespaces 的数据域）。"""
    action = option(sub, flag)
    if action is None:
        return False
    return action.required or any(group.required and action in group._group_actions for group in sub._mutually_exclusive_groups)


def other_required(sub: argparse.ArgumentParser) -> list[str]:
    """这个子命令别的必填项，各给一个它收的值。"""
    line: list[str] = []
    for action in sub._actions:
        if not action.required or not action.option_strings or action.option_strings[0] in OURS:
            continue
        value = str(action.choices[0]) if action.choices else "1" if action.type is not None else "x"
        line += [action.option_strings[0], value]
    return line


SUBCOMMANDS = subcommands()


def test_the_table_names_every_subcommand_of_the_wiring_tool() -> None:
    assert set(upgrade_module.WIRING_NEEDS) == set(SUBCOMMANDS)


@pytest.mark.parametrize("command", sorted(SUBCOMMANDS))
def test_what_the_table_says_a_subcommand_needs_is_what_its_own_parser_says(command: str) -> None:
    sub = SUBCOMMANDS[command]
    principal, namespace = upgrade_module.WIRING_NEEDS[command]
    for flag, given in (("--principal", principal), ("--namespace-id", namespace)):
        if must_be_given(sub, flag):
            assert given, f"{command} 不带 {flag} 会被接线工具以退出码 2 拒绝"
        if option(sub, flag) is None:
            assert not given, f"{command} 不收 {flag}"
    # 可带可不带的：数据域不带（开放哪些数据域不由部署工具拿输入去比）
    if option(sub, "--namespace-id") is not None and not must_be_given(sub, "--namespace-id"):
        assert not namespace


@pytest.mark.parametrize("command", sorted(SUBCOMMANDS))
def test_the_line_built_for_a_subcommand_is_one_the_wiring_tool_takes(command: str) -> None:
    line = upgrade_module.wiring_argv(RUN, OPTIONS, command, *other_required(SUBCOMMANDS[command]))
    assert line[:2] == [sys.executable, "/release/integration/scripts/coa-wiring"]
    parsed = wiring_cli.build_parser().parse_args(line[2:])  # 收不了会以 SystemExit(2) 退出
    assert parsed.step == command and parsed.region == "cn-northwest-1"


@pytest.mark.parametrize("command", sorted(SUBCOMMANDS))
def test_up_and_upgrade_build_the_same_line_for_the_same_subcommand(command: str) -> None:
    extra = other_required(SUBCOMMANDS[command])
    assert up_module._wiring(command, *extra)(RUN, OPTIONS) == upgrade_module._wiring(command, *extra)(RUN, OPTIONS)
    assert up_module._wiring(command, *extra)(RUN, OPTIONS) == upgrade_module.wiring_argv(RUN, OPTIONS, command, *extra)


def test_the_smoke_after_the_attach_names_the_data_domain_in_both_commands() -> None:
    """两条命令的 ``interceptor-smoke`` 都带着数据域；升级命令没有它时这一步记为跳过而不是失败。"""
    at = lambda line: line[line.index("--namespace-id") + 1]  # noqa: E731
    assert at(up_module.SEALED_SMOKE(types.SimpleNamespace(repo=RUN.repo, value=lambda name: VALUES.get(name, f"<{name}>"), work=pathlib.Path("/w")),
                                      OPTIONS)) == VALUES["LPCOA_NAMESPACE_ID"]
    assert at(upgrade_module.wiring_argv(RUN, OPTIONS, *upgrade_module.SEALED_SMOKE)) == VALUES["LPCOA_NAMESPACE_ID"]
    assert "LPCOA_NAMESPACE_ID" in upgrade_module.SEALED_SMOKE_INPUTS


def test_a_line_that_lacks_what_the_subcommand_requires_is_not_taken() -> None:
    """对照：这张表要是说 smoke-user-token 不要数据域，解析器不收。"""
    line: Any = upgrade_module.wiring_argv(RUN, OPTIONS, "smoke-user-token", *other_required(SUBCOMMANDS["smoke-user-token"]))
    at = line.index("--namespace-id")
    with pytest.raises(SystemExit) as refused:
        wiring_cli.build_parser().parse_args(line[2:at] + line[at + 2:])
    assert refused.value.code == 2


def test_without_a_data_domain_in_the_inputs_the_upgrades_smoke_is_skipped_and_says_which_input_is_missing() -> None:
    """``up`` 可以不给数据域就部署一套环境；这样的环境升级时，读数据的那一次做不了：记为跳过并说缺哪一项，不是
    “部署输入里没有 LPCOA_NAMESPACE_ID”的失败。"""
    from lpcoa_deploy.engine import StepSkipped

    values = {name: "given" for name in upgrade_module.SEALED_SMOKE_INPUTS if name != "LPCOA_NAMESPACE_ID"}
    with pytest.raises(StepSkipped) as skipped:
        upgrade_module._do_interceptor_smoke(types.SimpleNamespace(planning=False, values=values), OPTIONS)
    assert "LPCOA_NAMESPACE_ID" in str(skipped.value) and "LPCOA_SMOKE_USER_LOGIN" not in str(skipped.value)
