"""开放给 Agent 的数据域多于一个时，读数据的几步照样能做：每一次调用都点名 ``--namespace-id``。

不点名数据域 ID 的调用不读数据：1.0.11 起专用服务验过身份之后回一份这个人能查的数据域，开放一个时也一样；
1.0.10 在开放的多于一个时直接拒绝（“namespaceId is required”），只开放一个时替它用那一个。接线工具不靠这几种回答，
每一次都点名；发调用的几处一起在这里：不带用户的冒烟、按本人读数据的两步、限额和开关的两项独占检查。
"""

from __future__ import annotations

import copy

import pytest
from test_wiring_killswitch import KILL
from test_wiring_limits import LIMITS
from test_wiring_smoke import AS_USER, FIXTURE, UNGRANTED
from test_wiring_user_token import STEP
from wiring_fakes import IDS, NAMESPACE, OTHER_NAMESPACE, check, failed

from coa_wiring import steps

#: 第二个开放的数据域：测试账户在它上面没有授权（桩里这个账户的授权只在 NAMESPACE 上）。
SECOND = "12121212-3434-4565-8787-909090909090"
NAMED = {"namespaceId": NAMESPACE}


def every_call(world):
    """到了专用服务或控制台的每一次工具调用的参数。"""
    return [params["arguments"] for method, params in world.mcp_requests if method in ("tools/call", "console:tools/call")]


@pytest.fixture
def several(world):
    world.add_target()
    world.pin = sorted([NAMESPACE, SECOND])
    return world


# ---- 挂接之后按本人读数据的那一步 ----


@pytest.mark.parametrize("interceptor", [True, False])
def test_the_step_after_the_attach_passes_with_several_data_domains_open(several, run, interceptor):
    several.interceptor_attached = interceptor
    report = run(steps.smoke_user_token, **STEP, require_interceptor=interceptor)
    assert report.ok, failed(report)
    assert check(report, "valid.succeeded")["ok"] and check(report, "coa.audit_valid_is_user")["ok"]
    assert every_call(several) == [NAMED] * 5


def test_with_one_data_domain_open_the_calls_name_it_all_the_same(world, run):
    world.add_target()
    report = run(steps.smoke_user_token, **STEP)
    assert report.ok, failed(report)
    assert every_call(world) == [NAMED] * 5


def test_the_dry_run_shows_the_data_domain_the_calls_will_name(several, run):
    report = run(steps.smoke_user_token, execute=False, **STEP)
    assert sum(f'"namespaceId": "{NAMESPACE}"' in line for line in report.planned) == 3
    assert several.mcp_requests == []


# ---- 失败时说清是哪一种 ----


@pytest.mark.parametrize("step", [steps.smoke_user_token, steps.smoke_ungranted])
def test_a_data_domain_that_is_not_open_to_agents_stops_the_step_before_any_call_and_says_what_to_do(several, run, step):
    """输入里的数据域不在开放的那几个里：只读的核对先说出来，一次调用都不发。"""
    several.pin = sorted([OTHER_NAMESPACE, SECOND])
    report = run(step, **(STEP if step is steps.smoke_user_token else UNGRANTED))
    assert failed(report) == ["runtime.namespace_pinned"] and every_call(several) == []
    found = check(report, "runtime.namespace_pinned")
    assert found["actual"] == sorted([OTHER_NAMESPACE, SECOND])
    assert NAMESPACE in found["detail"] and "LPCOA_NAMESPACE_ID" in found["detail"] and "开放给 Agent" in found["detail"]
    assert "开放的只有它一个" in found["detail"] and "已经开放的数据域" in found["detail"]


@pytest.mark.parametrize(("pin", "said"), [([OTHER_NAMESPACE, SECOND], "没有开放给 Agent"), (None, "一个数据域都没有开放")])
def test_a_data_domain_closed_while_the_step_runs_is_named_as_the_reason(several, run, monkeypatch, pin, said):
    """只读的核对过了之后数据域才被收回（或者核对做不了）：按本人读的那一次被拒，说的是数据域，不是授权。"""
    tool_call = several.tool_call

    def closed_by_then(tool, arguments, meta=None, *, via_console=False):
        if via_console:
            several.pin = pin and sorted(pin)
        return tool_call(tool, arguments, meta, via_console=via_console)

    monkeypatch.setattr(several, "tool_call", closed_by_then)
    report = run(steps.smoke_user_token, **{**STEP, "coa_checks": False})
    assert failed(report) == ["valid.succeeded"]
    detail = check(report, "valid.succeeded")["detail"]
    assert said in detail and NAMESPACE in detail and "LPCOA_NAMESPACE_ID" in detail and "没有授权" not in detail


def test_an_account_without_a_grant_in_the_data_domain_is_named_as_the_reason(several, run):
    several.user_granted = False
    report = run(steps.smoke_user_token, **STEP)
    assert failed(report) == ["valid.succeeded"]
    detail = check(report, "valid.succeeded")["detail"]
    assert STEP["login"] in detail and NAMESPACE in detail and "没有授权" in detail and "权限" in detail
    assert "没有开放给 Agent" not in detail


def test_a_service_that_answers_a_choice_of_data_domains_is_named_as_the_reason(several, run, monkeypatch):
    """调用点名了数据域，专用服务却回了一份可选的数据域清单：到它那里的调用没有带上参数（控制台或网关丢了）。

    那个回答不是错误，``valid.succeeded`` 照样过；读没读到点名的数据域另有一项。"""
    tool_call = several.tool_call
    monkeypatch.setattr(several, "tool_call", lambda tool, _arguments, meta=None, **kw: tool_call(tool, {}, meta, **kw))
    report = run(steps.smoke_user_token, **STEP)
    assert failed(report) == ["valid.read_named_domain"]
    assert "没有到专用服务" in check(report, "valid.read_named_domain")["detail"]


def test_a_refusal_for_any_other_reason_keeps_the_general_explanation(several, run):
    several.console_sends_token = False
    report = run(steps.smoke_user_token, **STEP)
    assert "valid.succeeded" in failed(report)
    assert "--user-granted" in check(report, "valid.succeeded")["detail"]


# ---- 发调用的另外几处 ----


def test_the_smoke_without_a_user_names_the_data_domain(several, run):
    report = run(steps.smoke_ungranted, **{**UNGRANTED, "coa_checks": True})
    assert report.ok, failed(report)
    assert every_call(several) == [NAMED]
    assert check(report, "ungranted.no_user_code")["ok"] and check(report, "coa.audit_refused_no_user")["ok"]


def test_the_granted_smoke_names_the_data_domain_wherever_the_fixture_names_none(several, run):
    calls = steps.granted_calls(IDS, copy.deepcopy(FIXTURE), OTHER_NAMESPACE)
    report = run(steps.smoke_granted, calls=calls, **AS_USER)
    assert report.ok, failed(report)
    named = every_call(several)
    assert [arguments["namespaceId"] for arguments in named] == [NAMESPACE] * 7 + [OTHER_NAMESPACE] + [NAMESPACE] * 4
    # 伪造的翻页令牌走到了工具本身才被拒，不是倒在“没有点名数据域”上
    assert "Invalid nextToken" in next(row for row in report.data["calls"] if row["label"] == "refused.invented_page_token")["head"]


def test_a_fixture_that_names_a_data_domain_itself_is_left_as_it_is():
    fixture = copy.deepcopy(FIXTURE)
    fixture["calls"]["list_metrics"]["arguments"] = {"namespaceId": SECOND}
    extras = [{"tool": "query", "arguments": {"query": "x", "namespaceId": SECOND}}, {"tool": "query", "arguments": {"query": "y"}}]
    calls = {call.label: call.arguments for call in steps.granted_calls(IDS, {**fixture, "extra_refusals": extras}, OTHER_NAMESPACE)}
    assert calls["ok.list_metrics"] == {"namespaceId": SECOND}
    assert calls["refused.extra_1"] == {"query": "x", "namespaceId": SECOND}
    assert calls["refused.extra_2"] == {"query": "y", "namespaceId": NAMESPACE}
    assert calls["refused.other_namespace"] == {"namespaceId": OTHER_NAMESPACE}


def test_the_limits_check_names_the_data_domain(several, run):
    report = run(steps.check_limits, **LIMITS)
    assert report.ok, failed(report)
    assert every_call(several) and all(arguments == NAMED for arguments in every_call(several))


def test_the_switch_check_names_the_data_domain(several, run):
    report = run(steps.check_killswitch, **KILL)
    assert report.ok, failed(report)
    assert every_call(several) and all(arguments == NAMED for arguments in every_call(several))
