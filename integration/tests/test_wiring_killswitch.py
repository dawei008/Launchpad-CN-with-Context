"""切断开关：停用后被拒，启用后恢复；任何情况下都尝试重新启用。"""

from __future__ import annotations

import json

import pytest
from wiring_fakes import AWS_ARGS, BASE_ARGS, CONSOLE_URL, ISSUER, NAMESPACE, PRINCIPAL_ARGS, USER_LOGIN, WORKSPACE, World, check, failed

from coa_wiring import coa, guard, steps

KILL = {"probe_tool": "list_metrics", "attempts": 3}


@pytest.fixture
def world() -> World:
    world = World()
    world.add_target()
    world.granted = True
    return world


def test_disable_refuses_the_next_call_and_enable_restores(world, run):
    report = run(steps.check_killswitch, **KILL)
    assert report.ok, failed(report)
    assert world.mutations() == ["disable-service-identity", "enable-service-identity"]
    assert [row["label"] for row in report.data["calls"]] == ["baseline", "disabled 1", "enabled 1"]
    assert coa.NOT_ENABLED_TEXT in report.data["calls"][1]["head"]
    assert report.data["seconds_from_disable_to_first_refusal"] == 3.0
    assert world.enabled is True
    assert check(report, "disabled.readback")["ok"] and check(report, "enabled.readback")["ok"]


def test_dry_run_changes_nothing(world, run):
    report = run(steps.check_killswitch, execute=False, **KILL)
    assert report.ok and world.mutations() == [] and world.mcp_requests == [] and len(report.planned) == 4


def test_nothing_is_done_when_the_identity_is_not_enabled_to_begin_with(world, run):
    world.enabled = False
    report = run(steps.check_killswitch, **KILL)
    assert failed(report) == ["control.enabled_before"]
    assert world.mutations() == [] and world.tool_calls() == []


def test_nothing_is_disabled_when_the_baseline_call_does_not_pass_the_gate(world, run):
    """基线调用没有通过开关和限额（这里：当天的限额已经用完）：不动开关。"""
    world.limit_day = 1
    world.counters[world.clock.now().strftime("DAY#%Y%m%d")] = 1
    report = run(steps.check_killswitch, **KILL)
    assert failed(report) == ["baseline.succeeded"]
    assert world.mutations() == []


def test_the_baseline_is_judged_by_the_gate_not_by_a_grant(world, run):
    """没带令牌的调用读不到数据：“通过开关”看的是它过了开关之后因没有点名用户被拒，服务主体有没有授权都一样。"""
    for granted in (True, False):
        world.granted = granted
        report = run(steps.check_killswitch, **KILL)
        assert report.ok, failed(report)


def test_a_switch_without_effect_fails_and_the_identity_is_enabled_again(world, run):
    world.switch_works = False
    report = run(steps.check_killswitch, **KILL)
    assert failed(report) == ["disabled.next_call_refused"]
    assert [row["label"] for row in report.data["calls"]] == ["baseline", "disabled 1", "disabled 2", "disabled 3", "enabled 1"]
    assert report.data["seconds_from_disable_to_first_refusal"] is None
    assert world.mutations() == ["disable-service-identity", "enable-service-identity"] and world.enabled is True


def test_a_failed_enable_is_reported_and_leaves_the_identity_disabled(world, run):
    world.enable_fails = True
    report = run(steps.check_killswitch, **KILL)
    assert failed(report) == ["enable.control", "enabled.call_succeeds", "enabled.readback"]
    assert "has not been verified" in check(report, "enable.control")["actual"]
    assert world.enabled is False
    assert [row["label"] for row in report.data["calls"]][-3:] == ["enabled 1", "enabled 2", "enabled 3"]


# ---- 恢复：初始化函数的调用没有拿到应答 ----

DISABLE, ENABLE = "disable-service-identity", "enable-service-identity"


def test_enable_without_an_answer_is_tried_once_more(world, run):
    world.lambda_faults = [(ENABLE, 1, "before")]
    report = run(steps.check_killswitch, **KILL)
    assert report.ok, failed(report)
    assert world.mutations() == [DISABLE, ENABLE, ENABLE] and world.enabled is True


def test_enable_that_keeps_timing_out_is_recorded_as_a_failed_check(world, run):
    """重新启用时客户端报错（不是函数报错）：异常不往外抛，结果里有 enable.control 这一项，记为没过。"""
    world.lambda_faults = [(ENABLE, 1, "before"), (ENABLE, 2, "before")]
    report = run(steps.check_killswitch, **KILL)
    assert failed(report) == ["enable.control", "enabled.call_succeeds", "enabled.readback"]
    assert "ConnectionError" in check(report, "enable.control")["actual"]
    assert world.enabled is False  # 停在安全的一侧，结果如实报告


def test_cli_exits_1_with_the_enable_check_when_enable_gets_no_answer(world, invoke):
    world.lambda_faults = [(ENABLE, 1, "before"), (ENABLE, 2, "before")]
    code, document, err = invoke("check-killswitch", *BASE_ARGS, *PRINCIPAL_ARGS, *AWS_ARGS, "--execute")
    assert code == 1 and not check(document, "enable.control")["ok"] and "enable.control" in err


def test_disable_that_times_out_after_taking_effect_is_followed_by_enable(world, run):
    world.lambda_faults = [(DISABLE, 1, "after")]
    with pytest.raises(coa.CoaError, match="TimeoutError"):
        run(steps.check_killswitch, **KILL)
    assert world.mutations() == [DISABLE, ENABLE] and world.enabled is True


def test_enable_is_attempted_even_when_a_call_raises_while_disabled(world, run):
    original = world.tool_call

    def explode(tool, arguments, meta=None):
        if not world.enabled:
            raise RuntimeError("connection reset")
        return original(tool, arguments, meta)

    world.tool_call = explode
    with pytest.raises(RuntimeError):
        run(steps.check_killswitch, **KILL)
    assert world.mutations() == ["disable-service-identity", "enable-service-identity"] and world.enabled is True


def test_an_initializer_that_answers_for_another_principal_is_reported(world, run):
    world.initializer_principal = "99999999-0000-4000-8000-000000000000"
    report = run(steps.check_killswitch, **KILL)
    assert failed(report) == ["disable.principal"] and world.enabled is True


def test_cli_check_killswitch(invoke, world):
    args = ["check-killswitch", *BASE_ARGS, *PRINCIPAL_ARGS, *AWS_ARGS]
    code, document, _ = invoke(*args)
    assert code == 0 and document["mode"] == "dry-run" and world.mutations() == []
    code, document, _ = invoke(*args, "--execute")
    assert code == 0 and document["ok"] and world.enabled is True
    world.enable_fails = True
    code, document, err = invoke(*args, "--execute")
    assert code == 1 and "enable.control" in err


# ---- 网关上挂着拦截器：以测试账户本人经控制台发调用 ----
#
# 这一步保证的：停用之后经这个网关调 COA 的下一次调用被专用服务拒掉（它自己的那句话），重新启用之后调用又过
# 得了开关；基线不过就不动开关；任何情况下都尝试重新启用。挂着拦截器时不带令牌的调用到不了 COA，这几条由
# “以一个有授权的测试账户经控制台发的调用”担着：同一个开关、同一句拒绝，只是过了开关的那几次读到了数据。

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


def test_behind_the_interceptor_the_switch_is_checked_with_a_persons_calls(behind, run):
    report = run(steps.check_killswitch, person=PERSON, **KILL)
    assert report.ok, failed(report)
    assert report.data["behind_interceptor"] is True and check(report, "user.signed_in")["ok"]
    assert behind.mutations() == [DISABLE, ENABLE] and behind.enabled is True
    assert [(row["label"], row["via"], row["isError"]) for row in report.data["calls"]] == [
        ("baseline", "console", False), ("disabled 1", "console", True), ("enabled 1", "console", False)]
    assert coa.NOT_ENABLED_TEXT in report.data["calls"][1]["head"]  # 专用服务自己的那句拒绝，不是拦截器的
    # 没有一次直接经网关的调用，三次都是这个账户经控制台发的
    assert behind.tool_calls() == [] and console_calls(behind) == ["coa___list_metrics"] * 3
    # COA 记下的三行：两次按这个人执行，中间一次因停用被拒
    lines = [json.loads(event["message"]) for event in behind.audit]
    assert [(line["identity"], line["outcome"], line["reason"]) for line in lines] == [
        ("user", "ok", None), (None, "refused", "disabled"), ("user", "ok", None)]
    assert behind.sign_ins == [(USER_LOGIN, ISSUER, "password given")]


def test_behind_the_interceptor_a_switch_without_effect_is_found_by_the_persons_call(behind, run):
    """变异：停用不起作用——这个账户的调用照样读到数据。直连的调用在这里什么都看不出来（一律是拦截器的拒绝）。"""
    behind.switch_works = False
    report = run(steps.check_killswitch, person=PERSON, **KILL)
    assert failed(report) == ["disabled.next_call_refused"]
    assert behind.mutations() == [DISABLE, ENABLE] and behind.enabled is True


def test_behind_the_interceptor_the_interceptors_own_refusal_is_not_taken_for_the_switch(behind, run):
    """停用期间得到的必须是专用服务的那句话。拦截器的拒绝（这里：令牌没封进去）不算“开关起了作用”，基线就不过，什么都不改。"""
    behind.console_user_unsealed = "seal_unavailable"
    report = run(steps.check_killswitch, person=PERSON, **KILL)
    assert failed(report) == ["baseline.succeeded"] and behind.mutations() == []
    shown = check(report, "baseline.succeeded")["actual"]
    assert shown["http"] == 503 and shown["head"] == "gateway.data_identity_required (reason: seal_unavailable)"


@pytest.mark.parametrize("problem, check_id", [("user_granted", "baseline.succeeded"), ("console_sends_token", "baseline.succeeded")])
def test_behind_the_interceptor_nothing_is_disabled_when_the_person_reads_no_data(behind, run, problem, check_id):
    """账户在数据域里没有授权、控制台没有带上它的令牌：基线读不到数据，不动开关。"""
    setattr(behind, problem, False)
    report = run(steps.check_killswitch, person=PERSON, **KILL)
    assert failed(report) == [check_id] and behind.mutations() == []


def test_behind_the_interceptor_an_account_that_cannot_sign_in_changes_nothing(behind, run):
    report = run(steps.check_killswitch, person=steps.Person(**{**PERSON.__dict__, "login": "somebody-else"}), **KILL)
    assert failed(report) == ["user.signed_in"] and behind.mutations() == [] and console_calls(behind) == []


def test_behind_the_interceptor_the_step_refuses_to_run_without_an_account(behind, run):
    """不带令牌的调用在这里只会得到拦截器的拒绝：不给测试账户就不跑，演练也是，而且什么都没有改。"""
    for execute in (False, True):
        with pytest.raises(guard.Refused, match="--user-login"):
            run(steps.check_killswitch, execute=execute, **KILL)
    assert behind.mutations() == [] and behind.tool_calls() == [] and console_calls(behind) == []


def test_behind_the_interceptor_the_dry_run_says_whose_calls_they_are_and_changes_nothing(behind, run):
    report = run(steps.check_killswitch, execute=False, person=PERSON, **KILL)
    assert report.ok and behind.mutations() == [] and behind.mcp_requests == [] and behind.sign_ins == []
    assert len(report.planned) == 7 and USER_LOGIN in report.planned[0] and "smoke-analyst-password-v3" in report.planned[1]


def test_without_the_interceptor_an_account_given_anyway_is_not_used(world, run):
    """没挂拦截器的网关上：不带令牌的直连调用，等的是专用服务自己的拒绝。给了测试账户也不登录。"""
    report = run(steps.check_killswitch, person=PERSON, **KILL)
    assert report.ok, failed(report)
    assert report.data["behind_interceptor"] is False and world.sign_ins == [] and console_calls(world) == []
    assert [row["label"] for row in report.data["calls"]] == ["baseline", "disabled 1", "enabled 1"]
    assert world.tool_calls() == [("coa___list_metrics", {"namespaceId": NAMESPACE})] * 3


def test_cli_check_killswitch_behind_the_interceptor(invoke, behind, tmp_path):
    ca = tmp_path / "ca.pem"
    ca.write_text("-----BEGIN CERTIFICATE-----\nnot a real one\n-----END CERTIFICATE-----\n")
    args = ["check-killswitch", *BASE_ARGS, *PRINCIPAL_ARGS, *AWS_ARGS]
    code, document, _ = invoke(*args, "--execute")
    assert code == 2 and "--user-login" in document["error"] and behind.mutations() == []
    account = ["--console-url", CONSOLE_URL, "--console-ca-file", str(ca), "--console-workspace", WORKSPACE, "--idp-issuer", ISSUER,
               "--user-login", USER_LOGIN, "--user-password-parameter", "smoke-analyst-password-v3"]
    code, document, _ = invoke(*args, *account[:-2], "--execute")  # 只给了一部分
    assert code == 2 and "--user-password-parameter" in document["error"] and behind.mutations() == []
    code, document, _ = invoke(*args, *account[:-1], "smoke-analyst-password", "--execute")  # 不是这套环境的参数名
    assert code == 2 and "-v3" in document["error"]
    code, document, _ = invoke(*args, *account)
    assert code == 0 and document["mode"] == "dry-run" and behind.mutations() == []
    code, document, _ = invoke(*args, *account, "--execute")
    assert code == 0 and document["ok"] and behind.mutations() == [DISABLE, ENABLE]
