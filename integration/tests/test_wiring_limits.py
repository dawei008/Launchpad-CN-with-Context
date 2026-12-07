"""限额：读回，以及临时调低后的验证和恢复。"""

from __future__ import annotations

import datetime

import pytest
from wiring_fakes import AWS_ARGS, BASE_ARGS, CONSOLE_URL, ISSUER, PRINCIPAL_ARGS, USER_LOGIN, WORKSPACE, Clock, World, check, failed

from coa_wiring import coa, guard, steps

LIMITS = {"expect_per_minute": 300, "expect_per_day": 50000, "burst_limit": 3, "include_daily": False, "probe_tool": "list_metrics"}


@pytest.fixture
def world() -> World:
    world = World()
    world.add_target()
    world.granted = True
    return world


def test_dry_run_reads_back_the_effective_limits_and_changes_nothing(world, run):
    report = run(steps.check_limits, execute=False, **LIMITS)
    assert report.ok, failed(report)
    assert report.data["effective_limits"] == {"callsPerMinute": 300, "callsPerDay": 50000}
    assert world.mutations() == [] and world.mcp_requests == []
    assert any("set-service-identity-limits" in line and "coa3-v3-idp-init" in line for line in report.planned)


def test_readback_prefers_the_override_in_the_control_item(world, run):
    world.limit_minute = 60
    report = run(steps.check_limits, execute=False, **LIMITS)
    assert failed(report) == ["limits.calls_per_minute"] and check(report, "limits.calls_per_minute")["actual"] == 60


@pytest.mark.parametrize(
    ("mutate", "rule"),
    [
        (lambda w: w.runtime["environmentVariables"].update(MCP_SERVICE_CALLS_PER_MINUTE="120"), "limits.calls_per_minute"),
        (lambda w: w.runtime["environmentVariables"].pop("MCP_SERVICE_CALLS_PER_DAY"), "limits.calls_per_day"),
        (lambda w: setattr(w, "enabled", False), "control.enabled"),
    ],
)
def test_nothing_is_changed_when_the_readback_is_not_as_expected(world, run, mutate, rule):
    mutate(world)
    report = run(steps.check_limits, **LIMITS)
    assert failed(report) == [rule]
    assert world.mutations() == [] and world.tool_calls() == []


def test_nothing_is_changed_without_a_control_item(world, run):
    """新部署、还没 verify 过：没有控制项，也就没有验证记录。"""
    world.control_exists = False
    report = run(steps.check_limits, **LIMITS)
    assert failed(report) == [
        "runtime.namespace_pinned",  # 没有控制项，也就没有开放任何数据域
        "caller_role.verified_for_gateway_role",
        "caller_role.verified_after_role_creation",
        "control.enabled",
    ]
    assert world.mutations() == [] and world.tool_calls() == []


def test_minute_limit_refuses_the_calls_over_it_and_is_restored(world, run):
    report = run(steps.check_limits, **LIMITS)
    assert report.ok, failed(report)
    assert world.changes == [
        ("set-service-identity-limits", {"callsPerMinute": 3}),
        ("set-service-identity-limits", {"callsPerMinute": None}),
    ]
    calls = report.data["minute"]["calls"]
    assert [row["label"] for row in calls] == ["burst 1", "burst 2", "burst 3", "burst 4", "burst 5", "burst 6", "next minute"]
    # 每一次都不带用户令牌，所以每一次都被拒；通过限额的那几次被拒的原因是“没有点名用户”，超出的是限额
    assert [row["isError"] for row in calls] == [True] * 7
    assert [coa.NO_USER_CODE in row["head"] for row in calls] == [True, True, True, False, False, False, True]
    assert coa.RATE_MINUTE_TEXT in calls[3]["head"]
    assert world.limit_minute is None and report.data["minute"]["restored_to"] is None
    assert check(report, "restored.calls_per_minute") == {"id": "restored.calls_per_minute", "ok": True, "expected": 300, "actual": 300}
    assert [item["id"] for item in report.skipped] == ["day.third_call_refused"]


def test_the_burst_waits_for_a_fresh_minute(run):
    world = World(Clock(datetime.datetime(2026, 12, 1, 8, 0, 40, tzinfo=datetime.UTC)))
    world.add_target()
    world.granted = True
    report = run_in(world, steps.check_limits, **LIMITS)
    assert report.ok, failed(report)
    assert world.clock.sleeps[0] == 21  # 08:00:40 → 08:01:01
    assert check(report, "minute.burst_in_one_minute")["ok"]


def test_the_burst_waits_when_the_minute_already_has_calls(world, run):
    world.counters["MIN#202612010800"] = 2
    report = run(steps.check_limits, **LIMITS)
    assert report.ok, failed(report)
    assert world.clock.sleeps[0] == 59


def test_a_burst_that_crosses_the_minute_is_inconclusive_and_the_limit_is_restored(world, run):
    world.call_seconds = 12  # 6 次调用 72 秒
    report = run(steps.check_limits, **LIMITS)
    assert "minute.burst_in_one_minute" in failed(report)
    assert world.limit_minute is None


def test_a_limiter_that_does_not_refuse_fails_and_the_limit_is_restored(world, run):
    world.limiter_works = False
    report = run(steps.check_limits, **LIMITS)
    assert failed(report) == ["minute.next_calls_refused"]
    assert len(check(report, "minute.next_calls_refused")["actual"]) == 3
    assert world.limit_minute is None


def test_a_previous_override_is_put_back_not_cleared(world, run):
    world.limit_minute = 300
    world.limit_day = 50000
    report = run(steps.check_limits, **LIMITS)
    assert report.ok, failed(report)
    assert world.changes[-1] == ("set-service-identity-limits", {"callsPerMinute": 300})
    assert world.limit_minute == 300


def test_the_limit_is_restored_when_a_call_raises(world, run):
    original = world.tool_call

    def explode(tool, arguments, meta=None):
        if world.counters.get("MIN#202612010800", 0) >= 2:
            raise RuntimeError("connection reset")
        return original(tool, arguments, meta)

    world.tool_call = explode
    with pytest.raises(RuntimeError):
        run(steps.check_limits, **LIMITS)
    assert world.changes[-1] == ("set-service-identity-limits", {"callsPerMinute": None}) and world.limit_minute is None


# ---- 恢复 ----

SET = "set-service-identity-limits"


def sets(world):
    return [arguments for action, arguments in world.changes if action == SET]


def test_the_limit_is_restored_when_lowering_it_times_out_after_taking_effect(world, run):
    """调低限额的那次调用在函数生效之后才超时：限额已经是 3，必须恢复。"""
    world.lambda_faults = [(SET, 1, "after")]
    with pytest.raises(coa.CoaError, match="TimeoutError") as raised:
        run(steps.check_limits, **LIMITS)
    assert raised.value.uncertain
    assert sets(world) == [{"callsPerMinute": 3}, {"callsPerMinute": None}]
    assert world.limit_minute is None and world.tool_calls() == []


def test_cli_reports_the_restore_when_lowering_the_limit_times_out(world, invoke):
    world.lambda_faults = [(SET, 1, "after")]
    args = ["check-limits", *BASE_ARGS, *PRINCIPAL_ARGS, *AWS_ARGS, "--expect-calls-per-minute", "300", "--expect-calls-per-day", "50000", "--execute"]
    code, document, _ = invoke(*args)
    assert code == 3 and "TimeoutError" in document["error"]
    assert check(document, "minute.limit_restored")["ok"] and world.limit_minute is None


def test_a_restore_that_gets_no_answer_is_tried_once_more(world, run):
    world.lambda_faults = [(SET, 2, "before")]
    report = run(steps.check_limits, **LIMITS)
    assert report.ok, failed(report)
    assert sets(world) == [{"callsPerMinute": 3}, {"callsPerMinute": None}, {"callsPerMinute": None}]
    assert world.limit_minute is None and check(report, "minute.limit_restored")["ok"]


def test_a_restore_that_keeps_failing_is_a_failed_check_not_a_lost_exception(world, run):
    world.lambda_faults = [(SET, 2, "before"), (SET, 3, "before")]
    report = run(steps.check_limits, **LIMITS)
    assert failed(report) == ["minute.limit_restored", "restored.calls_per_minute"]
    assert "set-service-identity-limits" in check(report, "minute.limit_restored")["detail"]
    assert world.limit_minute == 3  # 替身里确实还停在测试值上，结果如实报告


def test_a_function_error_on_restore_is_not_retried(world, run):
    """初始化函数明确报错（不是没拿到应答）：重试没有意义。"""
    world.lambda_faults = [(SET, 2, "function_error")]
    report = run(steps.check_limits, **LIMITS)
    assert "minute.limit_restored" in failed(report) and len(sets(world)) == 2


def test_the_daily_limit_is_restored_when_lowering_it_times_out_after_taking_effect(world, run):
    world.lambda_faults = [(SET, 3, "after")]  # 第 3 次 set 是调低每日限额
    with pytest.raises(coa.CoaError, match="TimeoutError"):
        run(steps.check_limits, **{**LIMITS, "include_daily": True})
    assert sets(world)[-2:] == [{"callsPerDay": 6}, {"callsPerDay": None}]
    assert world.limit_day is None


def test_no_call_is_made_after_a_daily_limit_that_could_not_be_restored(world, run):
    world.lambda_faults = [(SET, 4, "before"), (SET, 5, "before")]
    report = run(steps.check_limits, **{**LIMITS, "include_daily": True})
    assert failed(report) == ["day.limit_restored", "restored.calls_per_day"]
    assert [row["label"] for row in report.data["day"]["calls"]] == ["day 1", "day 2", "day 3"]


def test_an_initializer_that_answers_for_another_principal_stops_the_burst(world, run):
    world.initializer_principal = "99999999-0000-4000-8000-000000000000"
    report = run(steps.check_limits, **LIMITS)
    assert failed(report) == ["minute.set_principal"]
    assert world.tool_calls() == [] and world.limit_minute is None


def test_daily_limit_refuses_the_third_call_and_is_restored(world, run):
    world.counters["DAY#20261201"] = 17
    report = run(steps.check_limits, **{**LIMITS, "include_daily": True})
    assert report.ok, failed(report)
    assert report.data["day"]["used_before"] == 17 + 4  # 每分钟那一段里成功的 4 次也计入当日
    assert ("set-service-identity-limits", {"callsPerDay": 23}) in world.changes
    assert world.changes[-1] == ("set-service-identity-limits", {"callsPerDay": None})
    rows = report.data["day"]["calls"]
    assert [row["isError"] for row in rows] == [True] * 4
    assert [coa.NO_USER_CODE in row["head"] for row in rows] == [True, True, False, True]
    assert coa.RATE_DAY_TEXT in rows[2]["head"]
    assert world.limit_day is None and report.skipped == []


def test_daily_limit_check_keeps_clear_of_utc_midnight(run):
    world = World(Clock(datetime.datetime(2026, 12, 1, 23, 57, 2, tzinfo=datetime.UTC)))
    world.add_target()
    world.granted = True
    report = run_in(world, steps.check_limits, **{**LIMITS, "include_daily": True})
    assert report.ok, failed(report)
    assert world.clock.now().date() == datetime.date(2026, 12, 2)
    assert report.data["day"]["used_before"] == 0


def test_cli_check_limits(invoke, world):
    args = ["check-limits", *BASE_ARGS, *PRINCIPAL_ARGS, *AWS_ARGS, "--expect-calls-per-minute", "300", "--expect-calls-per-day", "50000"]
    code, document, _ = invoke(*args)
    assert code == 0 and document["mode"] == "dry-run" and world.mutations() == []
    code, document, _ = invoke(*args, "--execute", "--include-daily")
    assert code == 0 and document["ok"], document
    code, document, _ = invoke(*args, "--burst-limit", "50")
    assert code == 2


def test_initializer_reports_a_function_error():
    class Broken:
        def invoke(self, **kwargs):
            return {"FunctionError": "Unhandled", "Payload": b'{"errorMessage": "no service identity named \'x\'"}'}

    with pytest.raises(coa.CoaError, match="no service identity named"):
        coa.Initializer(Broken(), "coa3-v3-idp-init", "x").disable()


def run_in(world: World, step, **arguments):
    from wiring_fakes import IDS, make_deps

    from coa_wiring.report import EXECUTE, Report

    report = Report(step.__name__, EXECUTE, IDS.as_dict(), world.clock.now)
    step(IDS, make_deps(world), report, **arguments)
    return report


# ---- 网关上挂着拦截器：以测试账户本人经控制台发调用 ----
#
# 这一步保证的：每分钟（和每日）限额确实拦得住——限额之内的调用过得去，超出的被专用服务以它那句话拒掉，下一
# 分钟（恢复之后）又过得去；验证完限额恢复成原值。挂着拦截器时不带令牌的调用到不了 COA（一次都不计数），这几条由
# “以一个有授权的测试账户经控制台发的调用”担着：计数算在服务身份上，对谁的调用都一样。

PERSON = steps.Person(
    console_url=CONSOLE_URL, ca_file="/outside/ca.pem", workspace=WORKSPACE, issuer=ISSUER,
    login=USER_LOGIN, password_parameter="smoke-analyst-password-v3", call_timeout=200,
)


def console_calls(world):
    return [params["name"] for method, params in world.mcp_requests if method == "console:tools/call"]


@pytest.fixture
def behind(world) -> World:
    world.interceptor_attached = True
    return world


def test_behind_the_interceptor_the_minute_limit_is_checked_with_a_persons_calls(behind, run):
    report = run(steps.check_limits, person=PERSON, **LIMITS)
    assert report.ok, failed(report)
    assert report.data["behind_interceptor"] is True
    assert behind.changes == [(SET, {"callsPerMinute": 3}), (SET, {"callsPerMinute": None})]
    assert report.data["before"]["label"] == "before" and report.data["before"]["isError"] is False
    calls = report.data["minute"]["calls"]
    assert [row["label"] for row in calls] == ["burst 1", "burst 2", "burst 3", "burst 4", "burst 5", "burst 6", "next minute"]
    # 限额之内的三次读到了数据；超出的三次被专用服务拒掉，文字是它那句话；下一分钟又读得到
    assert [row["isError"] for row in calls] == [False, False, False, True, True, True, False]
    assert all(coa.RATE_MINUTE_TEXT in row["head"] for row in calls[3:6]) and {row["via"] for row in calls} == {"console"}
    assert behind.tool_calls() == [] and len(console_calls(behind)) == 8
    # 调低之前的那一次落在当前这一分钟里，所以突发等到了下一个分钟才开始
    assert behind.clock.sleeps[0] == 56 and check(report, "minute.burst_in_one_minute")["ok"]
    assert behind.limit_minute is None and check(report, "restored.calls_per_minute")["ok"]


def test_behind_the_interceptor_a_limiter_that_does_not_refuse_is_found(behind, run):
    """变异：限额不起作用。直连的调用在这里一次都不计数，只有本人的调用看得出来。"""
    behind.limiter_works = False
    report = run(steps.check_limits, person=PERSON, **LIMITS)
    assert failed(report) == ["minute.next_calls_refused"] and behind.limit_minute is None


def test_behind_the_interceptor_the_daily_limit_too(behind, run):
    report = run(steps.check_limits, person=PERSON, **{**LIMITS, "include_daily": True})
    assert report.ok, failed(report)
    day = report.data["day"]["calls"]
    assert [(row["label"], row["isError"]) for row in day] == [("day 1", False), ("day 2", False), ("day 3", True), ("after restore", False)]
    assert coa.RATE_DAY_TEXT in day[2]["head"] and behind.limit_day is None


@pytest.mark.parametrize("problem", ["user_granted", "console_sends_token"])
def test_behind_the_interceptor_no_limit_is_touched_when_the_person_reads_no_data(behind, run, problem):
    setattr(behind, problem, False)
    report = run(steps.check_limits, person=PERSON, **LIMITS)
    assert failed(report) == ["user.call_admitted_before"] and behind.mutations() == []


def test_behind_the_interceptor_a_refusal_by_the_interceptor_is_not_a_call_within_the_limit(behind, run):
    behind.console_user_unsealed = "token_unavailable"
    report = run(steps.check_limits, person=PERSON, **LIMITS)
    assert failed(report) == ["user.call_admitted_before"] and behind.mutations() == []
    assert check(report, "user.call_admitted_before")["actual"]["head"] == "gateway.data_identity_required (reason: token_unavailable)"


def test_behind_the_interceptor_a_slow_burst_is_inconclusive_and_the_limit_is_restored(behind, run):
    behind.call_seconds = 12  # 经控制台的 6 次调用 72 秒
    report = run(steps.check_limits, person=PERSON, **LIMITS)
    assert "minute.burst_in_one_minute" in failed(report) and behind.limit_minute is None


def test_behind_the_interceptor_the_limits_step_refuses_to_run_without_an_account(behind, run):
    for execute in (False, True):
        with pytest.raises(guard.Refused, match="--user-login"):
            run(steps.check_limits, execute=execute, **LIMITS)
    assert behind.mutations() == [] and behind.tool_calls() == []


def test_behind_the_interceptor_the_dry_run_of_the_limits_changes_nothing(behind, run):
    report = run(steps.check_limits, execute=False, person=PERSON, **LIMITS)
    assert report.ok and behind.mutations() == [] and behind.mcp_requests == [] and behind.sign_ins == []
    assert USER_LOGIN in report.planned[0] and any("不成功就不动限额" in line for line in report.planned)


def test_without_the_interceptor_the_limits_are_checked_without_a_sign_in_whatever_account_is_given(world, run):
    report = run(steps.check_limits, person=PERSON, **LIMITS)
    assert report.ok, failed(report)
    assert report.data["behind_interceptor"] is False and world.sign_ins == [] and console_calls(world) == []
    assert "before" not in report.data and len(world.tool_calls()) == 7
    assert [row["isError"] for row in report.data["minute"]["calls"]] == [True] * 7


def test_cli_check_limits_behind_the_interceptor(invoke, behind, tmp_path):
    ca = tmp_path / "ca.pem"
    ca.write_text("-----BEGIN CERTIFICATE-----\nnot a real one\n-----END CERTIFICATE-----\n")
    args = ["check-limits", *BASE_ARGS, *PRINCIPAL_ARGS, *AWS_ARGS, "--expect-calls-per-minute", "300", "--expect-calls-per-day", "50000", "--execute"]
    code, document, _ = invoke(*args)
    assert code == 2 and "--user-login" in document["error"] and behind.mutations() == []
    code, document, _ = invoke(
        *args, "--console-url", CONSOLE_URL, "--console-ca-file", str(ca), "--console-workspace", WORKSPACE, "--idp-issuer", ISSUER,
        "--user-login", USER_LOGIN, "--user-password-parameter", "smoke-analyst-password-v3")
    assert code == 0 and document["ok"] and document["data"]["behind_interceptor"] is True
