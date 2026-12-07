"""通道冒烟（部署时做，不需要数据域）、不带数据域建目标、不带数据域的只读核对。

开放哪个数据域是在控制台的数据域页面上定的。接线工具在部署时要证明的是另外两件事：通道接通了
（网关 → 目标 → 专用服务 → 控制项），而且没有用户令牌的调用读不到任何东西。
"""

from __future__ import annotations

import dataclasses

import pytest
from wiring_fakes import AWS_ARGS, BASE_ARGS, IDS, NAMESPACE, OTHER_NAMESPACE, PRINCIPAL, check, failed

from coa_wiring import coa, guard, steps

#: 部署时的标识：有主体，没有数据域。
NO_NAMESPACE = dataclasses.replace(IDS, namespace_id=None)
CHANNEL = {"probe_tool": guard.LIST_TOOL, "ids": NO_NAMESPACE}
PRINCIPAL_ONLY = ["--principal", PRINCIPAL]


# ---- 通道冒烟 ----


def test_on_a_fresh_deployment_the_call_is_refused_because_nothing_is_open(world, run):
    world.add_target()
    world.pin, world.pin_set_at, world.pin_set_by = None, None, None
    report = run(steps.smoke_channel, **CHANNEL)
    assert report.ok, failed(report)
    assert world.tool_calls() == [("coa___list_data_domains", {})]
    assert check(report, "channel.nothing_open")["ok"] and check(report, "tools.exactly_seven")["ok"]
    assert report.data["open"] == {"namespaces": [], "setBy": None, "setAt": None}
    assert report.data["calls"][0]["isError"] is True
    assert world.changes == []  # 什么都没改


def test_once_a_data_domain_is_open_the_call_is_refused_for_naming_no_user(world, run):
    """数据域是在控制台里开放的，之后重跑这一步：被拒的原因换成“没有点名用户”，照样通过。"""
    world.add_target()
    world.pin = [NAMESPACE, OTHER_NAMESPACE]
    report = run(steps.smoke_channel, **CHANNEL)
    assert report.ok, failed(report)
    assert check(report, "channel.refused_for_naming_no_user")["ok"]
    assert report.data["open"]["namespaces"] == sorted([NAMESPACE, OTHER_NAMESPACE])
    assert world.changes == []


@pytest.mark.parametrize("pin", [None, [NAMESPACE]])
def test_behind_the_interceptor_the_call_is_refused_by_it_and_the_rest_is_still_checked(world, run, pin):
    """升级命令先挂拦截器、后到最后一个关口，那时再做通道冒烟：没带主体令牌的调用被拦截器先拒，到不了 COA。
    核对的是拦截器的拒绝；COA 一侧的两种原因记为跳过并写明为什么；七个工具和控制项照样核对。"""
    world.add_target()
    world.pin = pin
    world.interceptor_attached = True
    report = run(steps.smoke_channel, **CHANNEL)
    assert report.ok, failed(report)
    assert report.data["behind_interceptor"] is True
    assert check(report, "channel.refused")["ok"] and check(report, "channel.refused_by_interceptor")["ok"]
    assert steps.INTERCEPTOR_NO_PERSON in report.data["calls"][0]["head"]
    assert {item["id"]: item["reason"] for item in report.skipped} == {
        "channel.nothing_open": steps.BEHIND_INTERCEPTOR, "channel.refused_for_naming_no_user": steps.BEHIND_INTERCEPTOR}
    assert check(report, "tools.exactly_seven")["ok"] and check(report, "control.readable")["ok"] and check(report, "channel.no_internal_ids")["ok"]
    assert report.data["open"]["namespaces"] == sorted(pin or [])
    assert world.tool_calls() == [("coa___list_data_domains", {})]
    assert world.audit == [] and world.changes == []


def test_behind_the_interceptor_a_refusal_by_coa_itself_fails_the_smoke(world, run):
    """网关说挂着拦截器，调用却到了 COA：拦截器没有在请求路径上。"""
    world.add_target()
    world.interceptor_attached = True
    world.interceptor_in_path = False
    report = run(steps.smoke_channel, **CHANNEL)
    assert not report.ok and failed(report) == ["channel.refused_by_interceptor"]


def test_without_an_interceptor_nothing_is_skipped(world, run):
    """没挂拦截器（从零部署第一次运行，这一步排在挂接之前）：COA 一侧的原因是真的核对过的，没有一项记为跳过。"""
    world.add_target()
    world.pin, world.pin_set_at, world.pin_set_by = None, None, None
    report = run(steps.smoke_channel, **CHANNEL)
    assert report.ok and report.data["behind_interceptor"] is False and report.skipped == []
    assert check(report, "channel.nothing_open")["ok"]


def test_behind_the_interceptor_the_dry_run_says_what_is_not_checked(world, run):
    world.add_target()
    world.interceptor_attached = True
    report = run(steps.smoke_channel, execute=False, **CHANNEL)
    assert report.ok and any(steps.INTERCEPTOR_NO_PERSON in line and "不核对" in line for line in report.planned)
    assert not any(coa.NO_PIN_TEXT in line for line in report.planned)
    assert world.tool_calls() == []


def test_a_call_that_is_answered_fails_the_smoke(world, run):
    """没有用户令牌的调用拿到了回答：不管回答里是什么，这一步都不算过。"""
    world.add_target()
    world.service_fallback, world.granted = True, True
    report = run(steps.smoke_channel, **CHANNEL)
    # 回答里还带着数据域的 ID：三项都不过
    assert failed(report) == ["channel.refused", "channel.refused_for_naming_no_user", "channel.no_internal_ids"]


def test_nothing_open_but_refused_for_another_reason_is_not_a_pass(world, run):
    """控制项里一个都没开放，专用服务却说的是别的：它没在读控制项（这里：不看控制项的 runtime）。"""
    world.add_target()
    world.pin = None
    world.honours_pin = False
    report = run(steps.smoke_channel, **CHANNEL)
    assert failed(report) == ["channel.nothing_open"]
    assert "没有读到控制项" in check(report, "channel.nothing_open")["detail"]


def test_something_open_but_refused_as_if_nothing_were_is_not_a_pass(world, run):
    """控制项里有开放的，专用服务却说一个都没有：它读的不是这一项。"""
    world.add_target()
    world.honours_pin, world.unheeded_serves = False, []
    report = run(steps.smoke_channel, **CHANNEL)
    assert failed(report) == ["channel.refused_for_naming_no_user"]


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (lambda w: setattr(w, "enabled", False), ["control.enabled"]),
        (lambda w: setattr(w, "pin_item", {"S": NAMESPACE}), ["control.readable"]),
        (lambda w: w.published_tools.pop(), ["tools.exactly_seven"]),
        (lambda w: w.published_tools.append({"name": "coa___drop_table"}), ["tools.exactly_seven"]),
    ],
)
def test_no_call_is_made_when_the_control_item_or_the_tool_list_is_not_as_expected(world, run, mutate, expected):
    world.add_target()
    mutate(world)
    report = run(steps.smoke_channel, **CHANNEL)
    assert failed(report) == expected
    assert world.tool_calls() == []


def test_the_refusal_must_not_name_the_principal_or_an_open_data_domain(world, run):
    world.add_target()
    world.refusal_names_ids = True
    report = run(steps.smoke_channel, **CHANNEL)
    assert failed(report) == ["channel.no_internal_ids"]


def test_without_a_ready_target_nothing_is_called(world, run):
    report = run(steps.smoke_channel, **CHANNEL)
    assert not report.ok and world.tool_calls() == []
    world.add_target(status="CREATING")
    report = run(steps.smoke_channel, **CHANNEL)
    assert not report.ok and world.tool_calls() == []


def test_the_dry_run_calls_nothing_and_says_what_it_would_do(world, run):
    world.add_target()
    report = run(steps.smoke_channel, execute=False, **CHANNEL)
    assert report.ok, failed(report)
    assert world.tool_calls() == [] and world.mcp_requests == [] and world.changes == []
    plan = "\n".join(report.planned)
    assert "coa___list_data_domains" in plan and coa.NO_PIN_TEXT in plan and coa.NO_USER_CODE in plan


def test_the_command_needs_a_principal_and_no_data_domain(world, invoke):
    world.add_target()
    world.pin = None
    code, result, _ = invoke("smoke-channel", *BASE_ARGS, *PRINCIPAL_ONLY, *AWS_ARGS, "--execute")
    assert code == 0 and result["ok"] is True
    assert "namespace_id" not in result["inputs"] and result["inputs"]["principal"] == PRINCIPAL
    assert world.tool_calls() == [("coa___list_data_domains", {})]
    with pytest.raises(SystemExit):
        invoke("smoke-channel", *BASE_ARGS, *AWS_ARGS, "--execute")  # 没有主体：读不了控制项


def test_the_text_the_smoke_looks_for_is_the_one_the_service_says():
    """“一个都没开放”的拒绝文字、第七个工具的名字，都取自 COA 的源码。"""
    import pathlib

    root = pathlib.Path(__file__).resolve().parents[2] / "coa/packages/mcp-server/src/coa_mcp"
    assert f'"{coa.NO_PIN_TEXT}: ' in (root / "service_mode.py").read_text()
    assert f"def {guard.LIST_TOOL}(" in (root / "service_tools.py").read_text()


# ---- 建目标不需要数据域 ----


def test_the_target_is_created_while_nothing_is_open(world, invoke):
    world.pin = None
    code, result, _ = invoke(
        "create-target", *BASE_ARGS, *PRINCIPAL_ONLY, *AWS_ARGS, "--execute", "--ready-timeout-seconds", "60", "--poll-seconds", "5"
    )
    assert code == 0 and result["ok"] is True, result.get("checks")
    assert [name for name, _ in world.changes] == ["create_gateway_target"]
    assert "runtime.namespace_pinned" not in {item["id"] for item in result["checks"]}


def test_a_data_domain_given_to_create_target_must_be_open(world, invoke):
    """可以给：给了就核对它在开放的数据域里；不在就不建。"""
    world.pin = [OTHER_NAMESPACE]
    code, result, _ = invoke(
        "create-target", *BASE_ARGS, *PRINCIPAL_ONLY, "--namespace-id", NAMESPACE, *AWS_ARGS, "--execute",
        "--ready-timeout-seconds", "60", "--poll-seconds", "5",
    )
    assert code != 0 and "runtime.namespace_pinned" in failed(result)
    assert world.changes == []


# ---- 不带数据域的只读核对（升级的阶段二之前） ----


@pytest.mark.parametrize("pin", [None, [], [NAMESPACE], [NAMESPACE, OTHER_NAMESPACE]])
def test_whatever_is_open_passes_the_read_only_check_and_is_reported(world, run, pin):
    """开放哪些是控制台里定的：一个都没开放、开放了别的，都是正常状态，不和任何部署输入比。"""
    world.pin = pin
    report = run(steps.check_namespaces, execute=False, ids=NO_NAMESPACE)
    assert report.ok, failed(report)
    assert report.data["pin"]["controlItem"] == sorted(pin or [])
    assert "pin.is_namespace_id" not in {item["id"] for item in report.as_dict()["checks"]}


def test_the_read_only_check_fails_on_a_control_item_nobody_can_read(world, run):
    world.pin_item = {"S": NAMESPACE}
    report = run(steps.check_namespaces, execute=False, ids=NO_NAMESPACE)
    assert failed(report) == ["pin.readable"]


def test_the_read_only_check_runs_from_the_command_line_without_a_data_domain(world, invoke):
    world.pin = [OTHER_NAMESPACE]
    code, result, _ = invoke("check-namespaces", *BASE_ARGS, *PRINCIPAL_ONLY, *AWS_ARGS)
    assert code == 0 and result["ok"] is True
    code, result, _ = invoke("check-namespaces", *BASE_ARGS, *PRINCIPAL_ONLY, "--namespace-id", NAMESPACE, *AWS_ARGS)
    assert code != 0 and failed(result) == ["pin.is_namespace_id"]
