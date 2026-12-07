"""check-pin 不把开放的数据域指到一个真实的数据域上。

``LPCOA_UNPINNED_NAMESPACE_ID`` 是“另一个不开放的命名空间”：一个真实存在、有意不对 Launchpad 开放的数据域。
控制项指着谁，带着用户令牌的调用就按**用户本人**在那里的授权判定：在那个数据域有授权的人、平台管理员
（全局角色在每个数据域都算数）经 Launchpad 读到的就是它，而且因为网关目标调用时不带 ``namespaceId``，
是不声不响地换了数据域。所以 check-pin 的第二段用工具现生成的、不存在的数据域，操作者给不了；恢复不了时退到清空。
运行时一侧的事实由 COA 专用服务的单元测试证明（``coa/packages/mcp-server/tests/unit`` 里
``TestWhileThePinPointsElsewhere`` 那一组）。
"""

from __future__ import annotations

import pytest
from wiring_fakes import NAMESPACE, OTHER_NAMESPACE, World

from coa_wiring import steps

ACTION = "set-service-identity-namespaces"
PIN = {"probe_tool": "list_metrics", "attempts": 3}


@pytest.fixture
def world() -> World:
    world = World()
    world.add_target()
    world.granted = True
    return world


def test_check_pin_never_points_the_live_endpoint_at_a_namespace_an_operator_could_name(world, run):
    """三次写入的第二次是工具现生成的随机 ID，不是任何人点名的数据域。"""
    report = run(steps.check_pin, **PIN)
    assert report.ok
    written = [arguments["namespaces"] for action, arguments in world.changes if action == ACTION]
    assert written == [[], [report.data["pin"]["probeNamespace"]], [NAMESPACE]]
    assert OTHER_NAMESPACE not in [namespace for namespaces in written for namespace in namespaces]
    assert "other_namespace_id" not in steps.check_pin.__code__.co_varnames


def test_a_restore_that_fails_must_not_leave_the_endpoint_on_a_namespace_nobody_opened(world, run):
    world.lambda_faults = [(ACTION, 3, "function_error")]
    run(steps.check_pin, **PIN)
    assert OTHER_NAMESPACE not in (world.pin or [])
    assert world.pin is None  # 退到清空：什么都不开放


# ---- 每一条路径 ----------------------------------------------------------------------------
#
# check-pin 的任何一条路径上，控制项里会不会是一个真实的、不该开放的数据域。
# 进程在任意一步被强杀之后控制项里是什么，就是“这一次运行中控制项曾经是过的值”之一；所以下面把每一次写入生效之后
# 的值都记下来，逐个核对。

import itertools
import uuid

import wiring_fakes as fakes

from coa_wiring import coa

MODES = ("before", "after", "function_error")


def _values_held(world: World, monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """这一次运行里，控制项的数据域先后是过的每一个值（第一项是运行之前的）。"""
    held = [list(world.pin or [])]
    real = fakes.Lambda._apply

    def apply(self, event):
        try:
            return real(self, event)
        finally:
            if event["action"] == ACTION and list(world.pin or []) != held[-1]:
                held.append(list(world.pin or []))

    monkeypatch.setattr(fakes.Lambda, "_apply", apply)
    return held


def _is_generated(value: list[str]) -> bool:
    """恰好一个 v4 UUID，而且不是测试环境里任何一个“真实的”数据域。"""
    return (
        len(value) == 1
        and value[0] not in (NAMESPACE, OTHER_NAMESPACE)
        and str(uuid.UUID(value[0])) == value[0]
        and uuid.UUID(value[0]).version == 4
    )


# 一次或两次故障：第几次写数据域（1 清空、2 指向别处、3 写回、4 退到清空、5 没有）出什么事。
SINGLE = [((which, mode),) for which in (1, 2, 3, 4) for mode in MODES]
DOUBLE = [((3, a), (4, b)) for a, b in itertools.product(MODES, MODES)] + [((2, a), (3, b)) for a, b in itertools.product(MODES, MODES)]


@pytest.mark.parametrize("faults", [(), *SINGLE, *DOUBLE], ids=lambda faults: "+".join(f"{w}{m}" for w, m in faults) or "none")
def test_whatever_fails_the_control_item_only_ever_holds_the_original_nothing_or_the_generated_id(world, run, monkeypatch, faults):
    held = _values_held(world, monkeypatch)
    world.lambda_faults = [(ACTION, which, mode) for which, mode in faults]
    try:
        run(steps.check_pin, **PIN)
    except coa.CoaError:
        pass  # 前两次写入的故障会抛出来；恢复已经在 finally 里做过
    for value in held:
        assert value in ([NAMESPACE], []) or _is_generated(value), held
    # 运行结束时：原值，或者清空；只有“写回和清空都没做成”时才会停在生成的那个 ID 上。
    final = list(world.pin or [])
    wrote_back_and_clear_both_failed = {which for which, mode in faults if mode != "after"} >= {3, 4}
    if _is_generated(final):
        assert wrote_back_and_clear_both_failed, (faults, held)
    else:
        assert final in ([NAMESPACE], [])


def test_two_runs_never_use_the_same_generated_id_and_no_argument_or_variable_supplies_it(world, run, monkeypatch):
    seen = []
    for _ in range(3):
        report = run(steps.check_pin, **PIN)
        seen.append(report.data["pin"]["probeNamespace"])
        assert world.pin == [NAMESPACE]
    assert len(set(seen)) == 3 and all(_is_generated([value]) for value in seen)
    # 生成它的只有 Deps 的默认工厂；命令行解析和环境变量里都没有它的入口。
    import inspect

    from coa_wiring import cli

    assert "new_namespace_id" not in inspect.getsource(cli)
    assert "environ" not in inspect.getsource(steps.check_pin)


def test_a_pin_somebody_else_took_away_during_the_run_is_not_put_back(world, run, monkeypatch):
    real = fakes.Lambda._apply
    writes = {"n": 0}

    def apply(self, event):
        answer = real(self, event)
        if event["action"] == ACTION:
            writes["n"] += 1
            if writes["n"] == 2:
                # 本次运行刚把控制项指向生成的 ID；另一位管理员此刻读到它、有条件地清空了（他的工具读回是空，退出码 0）。
                world.pin = None
        return answer

    monkeypatch.setattr(fakes.Lambda, "_apply", apply)
    run(steps.check_pin, **PIN)
    assert world.pin is None
