"""分阶段验收：部署走到 4b，COA 还没接到网关上、数据页面还没接通的时候先验控制台。

依赖还没有的东西的项记 not-run 和理由，没有一项因此记成通过；不依赖的检查照常执行、照常能变红。
"""

from __future__ import annotations

import json
import pathlib

import acceptance_fakes as fakes
import pytest
from acceptance_support import EXECUTE, failed, result_of, statuses, summary_of
from test_acceptance_cli import base

from lpcoa_acceptance import cli, items

I = items  # noqa: E741
NO_WIRING = ("--without-coa-wiring", "the service runtime and the gateway target do not exist yet")
NO_DATA = ("--without-data-pages", "the entry does not know the console host's address yet")
WHOLE = {I.COA_TOOLS, I.SERVICE_TOKEN, I.KILLSWITCH, I.LIMITS, I.AGENT_QUESTIONS, I.DATA_PAGES, I.NO_GRANT}
PARTLY = {I.NEW_USER, I.DISABLE, I.SIGN_OUT, I.EXPIRY, I.TOKEN_MIXING, I.PROTECTION, I.PLATFORM}


def staged(files: dict[str, str]) -> list[str]:
    """接线之前的参数：没有 runtime 的 ARN，没有服务身份的主体，没有命名空间。"""
    return base(files, runtime_arn=None, principal=None, namespace_id=None, unpinned_namespace_id=None, fixture=None)


def test_a_round_before_the_wiring_runs_the_console_items_and_marks_the_rest_not_run(env, files, accept):
    env.wiring.targets.clear()  # 网关上还没有 COA 的目标
    code, out, err = accept("--round", "--first-admin-login", "--run-id", "r1", *EXECUTE, *NO_WIRING, *NO_DATA, base=staged(files))
    summary = summary_of(files, "r1")
    got = statuses(summary)
    assert code == cli.EXIT_NOT_OK, err  # 有没跑的：这一轮不是"通过"
    assert {n for n, status in got.items() if status == "not-run"} == WHOLE | PARTLY, got
    assert {n for n, status in got.items() if status == "pass"} == set(I.TITLES) - WHOLE - PARTLY and summary["ok"] is False
    reasons = {row["item"]: row["reason"] for row in summary["items"]}
    assert all(NO_WIRING[1] in reasons[n] for n in (I.COA_TOOLS, I.SERVICE_TOKEN, I.KILLSWITCH, I.LIMITS, I.AGENT_QUESTIONS, I.PROTECTION))
    assert not [url for _, url in env.requests if url.endswith("/protocol/openid-connect/token")]  # 没有去要服务身份的令牌
    assert all(NO_DATA[1] in reasons[n] for n in (I.DATA_PAGES, I.NO_GRANT, I.NEW_USER, I.DISABLE, I.SIGN_OUT, I.EXPIRY, I.TOKEN_MIXING))
    # 没有碰还没有的东西：没有跑接线工具的任何一步，没有发过一个数据请求
    assert not [step for kind, step in env.aws if kind == "coa-wiring"]
    assert not [url for _, url in env.requests if "/api/coa/data/" in url] and env.console.forwarded_as == []
    assert "COA is not wired yet" in next(row["detail"] for row in summary["steps"] if row["step"].startswith("identify"))


@pytest.mark.parametrize("number, ran, skipped", [
    (I.NEW_USER, "after_approval.signs_in", "after_approval.data_pages_answer_the_member"),
    (I.DISABLE, "after.session_refused", "after.data_pages_refused"),
    (I.SIGN_OUT, "provider_sign_out.ends_the_console_session", "console_sign_out.data_pages_refused_at_once"),
    (I.EXPIRY, "expired.a_new_sign_in_is_refused", "expired.data_pages_refused_at_once"),
    (I.TOKEN_MIXING, "console_session.is_not_a_v1_credential", "v1_credential.does_not_open_the_data_pages"),
    (I.PROTECTION, "host.instance_termination_protection_on", "logs.service_runtime_kept_90_days"),
])
def test_an_item_that_only_partly_needs_it_runs_its_other_checks_and_is_not_run(env, files, accept, number, ran, skipped):
    code, out, _ = accept("--items", str(number), "--expect", str(number), "--run-id", "r1", *EXECUTE, *NO_WIRING, *NO_DATA, base=staged(files))
    result = result_of(files, "r1", number)
    names = {check["name"]: check["status"] for check in result["checks"]}
    assert code == cli.EXIT_NOT_OK and result["status"] == "not-run" and failed(result) == [], out
    assert names.get(ran) == "pass" and skipped not in names and len(names) >= 3
    assert "was not run" in result["reason"]


@pytest.mark.parametrize("defect, number, expected", [
    (("console", "logout_revokes", False), I.SIGN_OUT, "console_sign_out.console_session_ended"),
    (("console", "expired_may_sign_in", True), I.EXPIRY, "expired.a_new_sign_in_is_refused"),
    (("console", "v1_accepts_session_values", True), I.TOKEN_MIXING, "console_session.is_not_a_v1_credential"),
    (("console", "first_sign_in_waits", False), I.NEW_USER, "first_sign_in.waits_for_approval"),
    (("console", "disable_stops_credentials", False), I.DISABLE, "after.credential_refused"),
    (("stores", "instance_protected", False), I.PROTECTION, "host.instance_termination_protection_on"),
])
def test_a_defect_outside_the_missing_part_still_fails_the_item(env, files, accept, defect, number, expected):
    """"还没有"不是遮羞布：不依赖它的检查红了，这一项就是 fail，不是 not-run。"""
    target, name, value = defect
    setattr(getattr(env, target), name, value)
    code, _, _ = accept("--items", str(number), "--expect", str(number), "--run-id", "r1", *EXECUTE, *NO_WIRING, *NO_DATA, base=staged(files))
    result = result_of(files, "r1", number)
    assert code == cli.EXIT_NOT_OK and result["status"] == "fail" and expected in failed(result)


def test_only_the_data_pages_missing_the_wiring_items_run(env, files, accept):
    env.ready_first_admin()
    chosen = f"{I.COA_TOOLS},{I.DATA_PAGES},{I.NO_GRANT},{I.SERVICE_TOKEN}"
    code, _, _ = accept("--items", chosen, "--expect", chosen, "--run-id", "r1", *EXECUTE, *NO_DATA)
    assert statuses(summary_of(files, "r1")) == {I.COA_TOOLS: "pass", I.DATA_PAGES: "not-run", I.NO_GRANT: "not-run", I.SERVICE_TOKEN: "pass"}
    assert [step for kind, step in env.aws if kind == "coa-wiring"] == ["precheck", "smoke-granted"]


def test_only_the_wiring_missing_the_data_page_items_run(env, files, accept):
    env.ready_first_admin()
    chosen = f"{I.COA_TOOLS},{I.SERVICE_TOKEN},{I.DATA_PAGES},{I.EXPIRY}"
    args = base(files, runtime_arn=None, principal=None, unpinned_namespace_id=None, fixture=None)  # 命名空间还是要的：数据页面那一项读它
    code, _, _ = accept("--items", chosen, "--expect", chosen, "--run-id", "r1", *EXECUTE, *NO_WIRING, base=args)
    assert statuses(summary_of(files, "r1")) == {I.COA_TOOLS: "not-run", I.SERVICE_TOKEN: "not-run", I.DATA_PAGES: "pass", I.EXPIRY: "pass"}


def test_before_the_wiring_the_namespace_is_asked_for_only_by_the_items_that_read_it(env, files, accept):
    """数据页面接通了、命名空间还没有（它随接线那一步来）：登录的几项连同它们的数据请求照常跑，读命名空间的两项要它。"""
    args = base(files, runtime_arn=None, principal=None, namespace_id=None, unpinned_namespace_id=None, fixture=None)
    chosen = f"{I.NEW_USER},{I.EXPIRY},{I.TOKEN_MIXING}"
    code, out, err = accept("--items", chosen, "--expect", chosen, "--run-id", "r1", *EXECUTE, *NO_WIRING, base=args)
    assert code == cli.EXIT_OK, err
    assert set(env.console.forwarded_as) >= {"lpcoa-acc-r1@example.com", "lpcoa-acc-r1-exp@example.com"}  # 数据请求真的发了
    for number in (I.DATA_PAGES, I.NO_GRANT):
        code, _, err = accept("--items", str(number), "--run-id", "r2", *EXECUTE, *NO_WIRING, base=args, deps=False)
        assert code == cli.EXIT_REFUSED and "--namespace-id" in err


@pytest.mark.parametrize("flags, without, named", [
    ([], {"runtime_arn": None}, "--runtime-arn"),
    ([*NO_DATA], {"runtime_arn": None}, "--runtime-arn"),  # 数据页面没接通不等于没有接线
    ([*NO_WIRING], {"runtime_arn": None, "namespace_id": None}, "--namespace-id"),  # 数据页面那几项还要它
    ([*NO_DATA], {"principal": None}, "--principal"),
])
def test_an_identifier_may_be_absent_only_for_what_was_declared_missing(env, files, accept, flags, without, named):
    code, _, err = accept("--round", *EXECUTE, *flags, base=base(files, **without), deps=False)
    assert code == cli.EXIT_REFUSED and "identifiers.given" in err and named in err
    assert env.requests == [] and env.aws == []


@pytest.mark.parametrize("reason", ["", "  ", "later"])
def test_the_reason_has_to_be_a_sentence(env, files, accept, reason):
    code, _, err = accept("--round", *EXECUTE, "--without-coa-wiring", reason, *NO_DATA, base=staged(files), deps=False)
    assert code == cli.EXIT_REFUSED and "without_coa_wiring.reason" in err


def test_a_runtime_arn_that_is_given_is_still_checked(env, files, accept):
    frozen = fakes.RUNTIME_ARN.replace("coa3_v3", "coa_dev")
    code, _, err = accept("--round", *EXECUTE, *NO_WIRING, *NO_DATA, base=base(files, runtime_arn=frozen), deps=False)
    assert code == cli.EXIT_REFUSED and "runtime" in err


def test_the_gateway_is_still_identified_before_the_wiring(env, files, accept):
    """接线之前也要认清目标：按名字查到的网关必须是这个控制台自己的那一个。"""
    env.console.platform_gateway = "another-gw-abcdefghij"
    code, _, err = accept("--items", str(I.BUILTIN_ADMIN), "--run-id", "r1", *EXECUTE, *NO_WIRING, *NO_DATA, base=staged(files))
    assert code == cli.EXIT_REFUSED and "不是同一套环境" in err
    assert not pathlib.Path(files["evidence"], "r1", f"item{I.BUILTIN_ADMIN}").exists()


def test_a_gateway_that_does_not_exist_is_a_refusal(env, files, accept):
    env.wiring.gateways.clear()
    code, _, err = accept("--items", str(I.BUILTIN_ADMIN), "--run-id", "r1", *EXECUTE, *NO_WIRING, *NO_DATA, base=staged(files))
    assert code == cli.EXIT_REFUSED, err


def test_the_rehearsal_says_what_will_not_be_run_and_calls_nothing(env, files, accept):
    code, out, _ = accept("--round", *NO_WIRING, *NO_DATA, base=staged(files), deps=False)
    plan = json.loads(out)
    assert code == cli.EXIT_OK and env.requests == [] and env.aws == []
    steps = {step["step"]: step for step in plan["planned"]}
    whole = [step for step in plan["planned"] if step.get("calls") == [] and step.get("not run")]
    assert len(whole) == len(WHOLE) and all(NO_WIRING[1] in step["not run"] or NO_DATA[1] in step["not run"] for step in whole)
    assert len([step for step in plan["planned"] if step.get("calls") and step.get("not run")]) == len(PARTLY)
    assert any("ListGateways" in call for call in next(step for name, step in steps.items() if name.startswith("identify"))["calls"])


def test_before_the_wiring_the_platform_item_builds_an_agent_without_a_tool_and_checks_the_rest(env, files, accept):
    """41 项挂的是网关上 COA 的目标（平台不带样例工具）。COA 还没接上时：Agent 不挂工具，问数据的那一轮和
    那场对话的几条检查不做，这一项记 not-run；记忆、追踪、成员之间看不到对方的对话照常验，题目文件也不要求。"""
    env.ready_model()
    code, out, _ = accept("--items", str(I.PLATFORM), "--expect", str(I.PLATFORM), "--run-id", "r1", *EXECUTE, *NO_WIRING, *NO_DATA,
                          base=[a for a in staged(files) if "agent-questions" not in a])
    result = result_of(files, "r1", I.PLATFORM)
    names = {check["name"]: check["status"] for check in result["checks"]}
    assert code == cli.EXIT_NOT_OK and result["status"] == "not-run" and failed(result) == [], out
    assert "the part that needs COA's service runtime was not run" in result["reason"]
    for ran in ("platform.agent_deployed", "memory.second_turn_recalls_the_first", "trace.has_model_activity",
                "sessions.another_member_cannot_read_one", "sessions.another_member_reads_none_of_the_conversation_elsewhere", "platform.agent_deleted"):
        assert names.get(ran) == "pass", (ran, names)
    assert not [name for name in names if name.startswith(("gateway_tool.", "tool_conversation."))]
    [agent] = env.console.agents.values()
    assert agent["name"].endswith("-tool") and agent["spec"]["tools"] == [] and agent["status"] == "deleted"
    assert len(env.console.chats) == 1  # 只有成员记颜色的那一场


def test_before_the_wiring_a_defect_in_the_rest_of_the_platform_item_still_fails_it(env, files, accept):
    env.ready_model()
    env.console.sessions_are_private = False
    code, _, _ = accept("--items", str(I.PLATFORM), "--expect", str(I.PLATFORM), "--run-id", "r1", *EXECUTE, *NO_WIRING, *NO_DATA, base=staged(files))
    result = result_of(files, "r1", I.PLATFORM)
    assert code == cli.EXIT_NOT_OK and result["status"] == "fail" and "sessions.another_member_cannot_read_one" in failed(result)


def test_the_two_lists_cover_every_item_that_touches_the_wiring_or_the_data_pages():
    """整项依赖和部分依赖的两张清单，与各项的代码对得上：用到 own_grants / data_api / 接线工具的项都在里面。"""
    root = pathlib.Path(items.__file__).parent
    text = "".join((root / name).read_text(encoding="utf-8") for name in ("items.py", "items_sso.py", "items_more.py"))
    assert set(I.NEED_WIRING) | set(I.NEED_DATA_PAGES) == WHOLE and set(I.PARTLY_NEED_WIRING) | set(I.PARTLY_NEED_DATA_PAGES) == PARTLY
    assert text.count("ctx.data_pages(it)") >= 12 and text.count("ctx.wired(it)") == 2


def test_without_the_end_user_step_item_27_runs_its_first_half_and_is_not_run(env, files, accept):
    """接线做完了、最终用户身份那一步还没做：没有人读得到数据（专用服务只按一次调用所替的那个人读）。这一项只验
    “不带用户令牌的调用被拒”，带数据的调用和"替谁做的"不执行，整项 not-run。"""
    reason = "the gateway has no interceptor yet; runbook step 5o is scheduled separately"
    env.wiring.interceptor_attached = False
    code, out, _ = accept("--items", str(I.COA_TOOLS), "--expect", str(I.COA_TOOLS), "--run-id", "r1", *EXECUTE, "--without-end-user-identity", reason, environ={})
    result = result_of(files, "r1", I.COA_TOOLS)
    names = {check["name"] for check in result["checks"]}
    assert code == cli.EXIT_NOT_OK and result["status"] == "not-run" and reason in result["reason"] and failed(result) == [], out
    assert "ungranted.no_user_code" in names and "coa_wiring.exit_status" in names
    assert not [name for name in names if name.startswith(("ok.", "user_with", "no_user_token"))]
    assert not [url for _, url in env.requests if url.endswith("/api/tools/call")]
    assert [step for kind, step in env.aws if kind == "coa-wiring"] == ["precheck", "smoke-ungranted"]
    env.wiring.service_fallback = True  # 专用服务还在按服务身份回答：这一半红了，这一项就是 fail
    code, _, _ = accept("--items", str(I.COA_TOOLS), "--expect", str(I.COA_TOOLS), "--run-id", "r2", *EXECUTE, "--without-end-user-identity", reason, environ={})
    assert result_of(files, "r2", I.COA_TOOLS)["status"] == "fail"


# ---- 环境正有人在用：不以第一个管理员登录，不跑独占的两项 ----

TEST_ADMIN = "e2e-r1-adm"
TEST_ADMIN_EMAIL = f"{TEST_ADMIN}@example.com"
TEST_ADMIN_ENVIRON = {"E2E_ADMIN_USER": TEST_ADMIN, "E2E_ADMIN_PASSWORD": "Chosen-for-the-test-0001"}
AS_TEST_ADMIN = ("--test-administrator", "the owner uses the first administrator: this round signs in as its own account", "--first-admin-email", TEST_ADMIN_EMAIL)


def _open_a_test_administrator(env) -> None:
    """为这一轮开的管理员：在 COA 的管理员组里，登录过一次（密码已经选定），控制台里是一个已批准的成员。"""
    user = env.idp.add_user("x", login=TEST_ADMIN, email=TEST_ADMIN_EMAIL, groups=["Admin"], secret=f"{fakes.SECRET_PREFIX}users/{TEST_ADMIN}")
    user["password"], user["temporary"] = TEST_ADMIN_ENVIRON["E2E_ADMIN_PASSWORD"], False
    env.console.users["user-test-adm"] = {"id": "user-test-adm", "username": TEST_ADMIN, "email": TEST_ADMIN_EMAIL, "role": "member", "status": "active",
                                          "workspaces": [fakes.WORKSPACE], "idp_sub": user["sub"], "epoch": 0}


def test_with_a_test_administrator_the_first_administrators_own_item_is_not_run_and_nothing_of_it_is_read(env, files, accept):
    """第一个管理员有人在用：这一轮以另开的管理员登录。22 项验的是第一个管理员自己的临时密码，不执行；它的密钥一次也不读。"""
    _open_a_test_administrator(env)
    code, out, _ = accept("--items", f"{I.FIRST_ADMIN},{I.DATA_PAGES}", "--expect", f"{I.FIRST_ADMIN},{I.DATA_PAGES}", "--run-id", "r1", *EXECUTE, *AS_TEST_ADMIN,
                          environ=TEST_ADMIN_ENVIRON)
    first, pages = result_of(files, "r1", I.FIRST_ADMIN), result_of(files, "r1", I.DATA_PAGES)
    assert code == cli.EXIT_NOT_OK and first["status"] == "not-run" and AS_TEST_ADMIN[1] in first["reason"] and first["checks"] == [], out
    assert pages["status"] == "pass", (pages["reason"], failed(pages))
    assert not [call for call in env.aws if "initial-admin-password" in call[1]]
    assert env.idp.users[fakes.FIRST_ADMIN_EMAIL]["temporary"] is True and fakes.FIRST_ADMIN_EMAIL not in {row["email"] for row in env.console.users.values()}


def test_with_a_test_administrator_the_second_half_of_item_27_is_carried_out_for_it(env, files, accept):
    _open_a_test_administrator(env)
    code, out, _ = accept("--items", str(I.COA_TOOLS), "--expect", str(I.COA_TOOLS), "--run-id", "r1", *EXECUTE, *AS_TEST_ADMIN, environ=TEST_ADMIN_ENVIRON)
    result = result_of(files, "r1", I.COA_TOOLS)
    assert code == 0 and result["status"] == "pass", (out, failed(result))
    assert {"user_with_a_grant.call_succeeds", "user_without_a_grant.call_is_refused"} <= {check["name"] for check in result["checks"]}


def test_a_test_administrator_does_not_go_with_the_first_administrators_first_sign_in(env, files, accept):
    code, _, err = accept("--items", str(I.DATA_PAGES), "--run-id", "r1", *EXECUTE, *AS_TEST_ADMIN, "--first-admin-login", environ=TEST_ADMIN_ENVIRON)
    assert code == cli.EXIT_REFUSED and "test_administrator.not_with_first_admin_login" in err and env.requests == []
    code, _, err = accept("--items", str(I.DATA_PAGES), "--run-id", "r1", *EXECUTE, "--test-administrator", "short", environ=TEST_ADMIN_ENVIRON)
    assert code == cli.EXIT_REFUSED and "test_administrator.reason" in err


def test_without_the_exclusive_items_the_switch_and_the_limits_are_left_alone(env, files, accept):
    """别人正在经网关用 COA：切断开关和打满限额这两项不执行，接线工具的这两个动作一次也不调。"""
    reason = "the owner and two other verification paths are calling COA through the gateway now"
    chosen = f"{I.KILLSWITCH},{I.LIMITS},{I.SERVICE_TOKEN}"
    code, out, _ = accept("--items", chosen, "--expect", chosen, "--run-id", "r1", *EXECUTE, "--without-exclusive-items", reason, environ={})
    assert code == cli.EXIT_NOT_OK, out
    for number in (I.KILLSWITCH, I.LIMITS):
        result = result_of(files, "r1", number)
        assert result["status"] == "not-run" and reason in result["reason"] and result["checks"] == []
    assert result_of(files, "r1", I.SERVICE_TOKEN)["status"] == "pass"
    assert not [call for call in env.aws if call[0] == "coa-wiring" and call[1] in ("killswitch", "ratelimit")]
    assert accept("--items", chosen, "--run-id", "r2", *EXECUTE, "--without-exclusive-items", "short", environ={})[0] == cli.EXIT_REFUSED


def test_the_rehearsal_says_which_items_these_options_leave_out(env, files, accept):
    chosen = f"{I.FIRST_ADMIN},{I.KILLSWITCH},{I.DATA_PAGES}"
    code, out, _ = accept("--items", chosen, "--run-id", "r1", *AS_TEST_ADMIN, "--without-exclusive-items", "another verification is calling COA right now",
                          environ=TEST_ADMIN_ENVIRON, deps=False)
    plan = json.loads(out)
    left_out = {step["step"].split(":")[0]: step.get("not run") for step in plan["planned"] if step["step"].startswith("item ")}
    assert code == 0 and plan["exclusive_items"] == []
    assert AS_TEST_ADMIN[1] in left_out[f"item {I.FIRST_ADMIN}"] and "another verification" in left_out[f"item {I.KILLSWITCH}"] and left_out[f"item {I.DATA_PAGES}"] is None


def test_a_whole_round_on_an_environment_in_use_passes_everything_it_runs(env, files, accept):
    """三个开关一起：整轮里除了说明过不跑的（22、29、30）和只做一部分的（21），每一项都通过；第一个管理员没有被登录过，内置管理员没有被登出。"""
    _open_a_test_administrator(env)
    code, out, _ = accept("--round", "--run-id", "r1", *EXECUTE, *AS_TEST_ADMIN, environ=TEST_ADMIN_ENVIRON,
                          *("--without-exclusive-items", "another verification is calling COA right now"),
                          *("--keep-builtin-admin-sessions", "the owner is signed in as the built-in administrator"))
    summary = summary_of(files, "r1")
    by_status = {status: sorted(row["item"] for row in summary["items"] if row["status"] == status) for status in ("pass", "fail", "not-run")}
    assert by_status["fail"] == [] and by_status["not-run"] == sorted([I.BUILTIN_ADMIN, I.FIRST_ADMIN, I.KILLSWITCH, I.LIMITS]), (out[-800:], by_status)
    assert len(by_status["pass"]) == len(I.ROUND) - 4 and code == cli.EXIT_NOT_OK
    assert env.idp.users[fakes.FIRST_ADMIN_EMAIL]["temporary"] is True  # 第一个管理员的临时密码还在：没有人替它登录过
    assert env.console.admin_epoch == 0  # 内置管理员没有被登出过


def test_with_others_using_the_builtin_administrator_item_21_does_not_sign_it_out(env, files, accept):
    """内置管理员登出一次，它在别处的会话也都失效。别人正在用它时：登录、会话、Cookie 照常验，登出那三条不做，整项 not-run。"""
    reason = "the owner and other workers are signed in as the built-in administrator"
    code, out, _ = accept("--items", str(I.BUILTIN_ADMIN), "--expect", str(I.BUILTIN_ADMIN), "--run-id", "r1", *EXECUTE, "--keep-builtin-admin-sessions", reason, environ={})
    result = result_of(files, "r1", I.BUILTIN_ADMIN)
    names = {check["name"] for check in result["checks"]}
    assert code == cli.EXIT_NOT_OK and result["status"] == "not-run" and reason in result["reason"] and failed(result) == [], out
    assert "session.cookie_attributes" in names and not [name for name in names if name.startswith("sign_out.")]
    assert not [url for method, url in env.requests if method == "POST" and url.endswith("/api/auth/logout")]
    code, _, _ = accept("--items", str(I.BUILTIN_ADMIN), "--expect", str(I.BUILTIN_ADMIN), "--run-id", "r2", *EXECUTE, environ={})
    assert code == 0 and {"sign_out.old_cookie_refused"} <= {check["name"] for check in result_of(files, "r2", I.BUILTIN_ADMIN)["checks"]}
    assert accept("--items", str(I.BUILTIN_ADMIN), "--run-id", "r3", *EXECUTE, "--keep-builtin-admin-sessions", "short", environ={})[0] == cli.EXIT_REFUSED


def test_a_test_administrator_is_named_with_its_email(env, files, accept):
    """不带邮箱时工具按“<登录名>@<realm>.invalid”找它的审计行：那是身份源只给第一个管理员的地址，另开的管理员不是它，
    结果是找不到行。缺的时候直接说，不去跑。"""
    _open_a_test_administrator(env)
    code, _, err = accept("--items", str(I.COA_TOOLS), "--expect", str(I.COA_TOOLS), "--run-id", "r1", *EXECUTE, *AS_TEST_ADMIN[:2], environ=TEST_ADMIN_ENVIRON)
    assert code == cli.EXIT_REFUSED and "test_administrator.with_its_email" in err and "--first-admin-email" in err
    assert env.requests == []

