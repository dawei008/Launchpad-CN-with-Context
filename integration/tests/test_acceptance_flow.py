"""整个流程在假环境上走一遍：假的控制台、假的入口和身份源、假的 AWS。"""

from __future__ import annotations

import json
import pathlib

import acceptance_fakes as fakes
import pytest
from acceptance_support import EXECUTE, failed, result_of, statuses, summary_of

from lpcoa_acceptance import items

ROUND = ("--round", *EXECUTE)
PREPARED = {  # 单独跑某一项之前，假环境里要先有的东西
    items.FIRST_ADMIN: [],
    items.AGENT: ["ready_model"],
    items.PLATFORM: ["ready_model", "ready_first_admin"],  # 问数据的那一轮由第一个管理员问
    items.AGENT_QUESTIONS: ["ready_model", "ready_first_admin"],  # 提问的是第一个管理员（在 COA 里有授权的人）
    items.COA_TOOLS: ["ready_first_admin"],
    items.DATA_PAGES: ["ready_first_admin"],
}


def test_a_whole_round_passes_on_a_healthy_environment(env, files, accept):
    code, out, err = accept(*ROUND, "--first-admin-login", "--run-id", "r1")
    summary = summary_of(files, "r1")
    assert code == 0, (err, [(row["item"], row["status"], row["reason"]) for row in summary["items"]])
    assert summary["ok"] is True and summary["not_run"] == []
    assert [row["item"] for row in summary["items"]] == sorted(items.TITLES)
    assert statuses(summary) == dict.fromkeys(items.TITLES, "pass")
    assert all(row["attempts"] == 1 and row["evidence"] == f"item{row['item']:02d}/attempt-01" for row in summary["items"])
    assert summary["deployment"] == {"prefix": "coa3", "env": "v3", "region": "cn-northwest-1", "launchpad_env": "v3",
                                     "gateway": "launchpad-gw-v3", "issuer": fakes.ISSUER}
    assert [(step["step"].split(":")[0], step["status"]) for step in summary["steps"]] == [("identify", "done"), ("teardown", "done")]
    assert "ALL EXPECTED ITEMS PASS" in out
    # 这几项各自说明没有覆盖什么
    uncovered = {number: str(result_of(files, "r1", number).get("highlights", {}).get("not covered here", "")) for number in items.TITLES}
    assert uncovered[items.BUILTIN_ADMIN] == "the same sign-in while the identity provider is stopped (a manual, exclusive drill)"
    assert uncovered[items.PROTECTION] == "what the deployment scripts refuse"
    assert uncovered[items.TOKEN_MIXING] == "a token of the identity provider at the console: the browser holds none, so there is nothing to try with"
    assert uncovered[items.BACKUPS].startswith("a restore drill into a database; the console host's ledger")


def test_a_whole_round_passes_while_the_provider_takes_applications_and_leaves_no_applicant_behind(env, files, accept):
    """申请页默认开着：第 35 项自己申请两个账号（一个批准、一个拒绝），整轮结束时都删掉，别人的申请不动。"""
    env.idp.registration_open = True
    someone = env.idp.apply_for("somebody-else", "Chosen-by-somebody-0001", "somebody@example.com")
    code, out, err = accept(*ROUND, "--first-admin-login", "--run-id", "r1")
    summary = summary_of(files, "r1")
    assert code == 0, (err, [(row["item"], row["status"], row["reason"]) for row in summary["items"]])
    assert statuses(summary) == dict.fromkeys(items.TITLES, "pass")
    assert env.idp.applications() == [someone]
    assert not [user for user in env.idp.users.values() if user["login"].startswith("lpcoa-acc-r1")]
    assert not [row for row in env.console.users.values() if row["username"].startswith("lpcoa-acc-r1")]
    assert list(summary["left_behind"]) == [f"model provider {fakes.PROVIDER} and its model"]


def test_the_round_deletes_what_it_created_and_keeps_the_environments_own(env, files, accept):
    accept(*ROUND, "--first-admin-login", "--run-id", "r1")
    member = "lpcoa-acc-r1@example.com"
    assert member not in env.idp.users and all(row["email"] != member for row in env.console.users.values())
    assert env.console.credentials == {} and all(agent["status"] == "deleted" for agent in env.console.agents.values())
    assert [p["name"] for p in env.console.providers.values()] == [fakes.PROVIDER]  # 模型提供方是环境自己的，不删
    assert fakes.FIRST_ADMIN_EMAIL in env.idp.users  # 第一个管理员是真账号，不删
    assert list(summary_of(files, "r1")["left_behind"]) == [f"model provider {fakes.PROVIDER} and its model"]
    # 独占的两项排在最后，一前一后
    assert [step for kind, step in env.aws if kind == "coa-wiring"] == ["precheck", "smoke-granted", "check-killswitch", "check-limits"]
    assert env.wiring.enabled is True and env.wiring.limit_minute is None  # 开关和限额都恢复了


def test_no_secret_reaches_the_evidence_or_the_output(env, files, accept):
    code, out, err = accept(*ROUND, "--first-admin-login", "--run-id", "r1")
    assert code == 0
    written = "".join(path.read_text() for path in pathlib.Path(files["evidence"]).rglob("*") if path.is_file())
    credentials = {headers["Authorization"].removeprefix("Bearer ") for _, headers in env.sent if headers.get("Authorization", "").startswith("Bearer lpat_")}
    secrets = {fakes.CONSOLE_PASSWORD, fakes.CHOSEN_PASSWORD, *env.idp.secrets.values(), *credentials}
    assert credentials and not env.idp.tokens  # 这一轮没有替浏览器向身份源要过任何令牌
    cookies = {value for _, headers in env.sent for value in headers.get("Cookie", "").split("; ") if "session" in value}
    assert secrets and cookies
    for secret in secrets | {cookie.split("=", 1)[1] for cookie in cookies}:
        assert secret not in written and secret not in out and secret not in err


def test_without_first_admin_login_the_round_passes_once_the_administrator_chose_a_password(env, files, accept):
    env.ready_first_admin()
    code, _, _ = accept(*ROUND, "--run-id", "r1")
    assert code == 0
    assert failed(result_of(files, "r1", items.FIRST_ADMIN)) == []
    assert env.idp.failed_sign_ins >= 1  # 临时密码被拒那一次


def test_an_administrator_who_never_signed_in_needs_first_admin_login(env, files, accept):
    code, _, _ = accept(*ROUND, "--run-id", "r1")
    result = result_of(files, "r1", items.FIRST_ADMIN)
    assert code == 1 and result["status"] == "fail" and "--first-admin-login" in result["reason"]
    assert env.idp.users[fakes.FIRST_ADMIN_EMAIL]["temporary"] is True  # 没有替他选密码
    summary = summary_of(files, "r1")
    assert statuses(summary)[items.DATA_PAGES] == "fail"  # 数据页面要用它登录
    # 没全部通过：默认不清理，留下的东西写在汇总里
    assert any(name.startswith("user lpcoa-acc-r1@example.com") for name in summary["left_behind"])
    assert "lpcoa-acc-r1@example.com" in env.idp.users


def test_teardown_alone_deletes_the_leftovers_of_a_run(env, files, accept):
    accept(*ROUND, "--first-admin-login", "--run-id", "r1", "--teardown-after", "never", "--keep-agent")
    assert "lpcoa-acc-r1@example.com" in env.idp.users
    kept = sorted(agent["name"] for agent in env.console.agents.values() if agent["status"] == "active")
    assert kept == ["lpacc-r1", "lpacc-r1-qd", "lpacc-r1-ql", "lpacc-r1-tool"]  # 四个 Agent 都留着
    assert len([email for email in env.idp.users if email.startswith("lpcoa-acc-r1")]) == 5 + 7  # 一堂课五个，加各项自己的成员
    code, out, _ = accept("--teardown", *EXECUTE, "--run-id", "r1")
    assert code == 0, out
    assert not [email for email in env.idp.users if email.startswith("lpcoa-acc-r1")]
    assert not [row for row in env.console.users.values() if row["email"].startswith("lpcoa-acc-r1")] and env.console.credentials == {}
    assert {agent["status"] for agent in env.console.agents.values()} == {"deleted"}
    summary = summary_of(files, "r1")
    assert all("kept on purpose" in what for what in summary["left_behind"].values())
    assert statuses(summary)[items.BUILTIN_ADMIN] == "pass"  # 清理不动各项的结果


def test_teardown_alone_keeps_the_items_the_run_was_judged_on(env, files, accept):
    """只跑了一部分并说明了针对哪些项的一轮：之后单独清理，汇总仍然针对那些项，不按全部的项重判成“没跑”。"""
    code, out, _ = accept("--items", "21", "--expect", "21", *EXECUTE, "--run-id", "r1")
    assert code == 0 and "ALL EXPECTED ITEMS PASS" in out
    code, out, _ = accept("--teardown", *EXECUTE, "--run-id", "r1")
    assert code == 0 and "ALL EXPECTED ITEMS PASS (expected: [21])" in out and "expected but not run" not in out
    summary = summary_of(files, "r1")
    assert summary["expected_items"] == [21] and summary["ok"] is True
    # 说了针对哪些项，就照说的判
    code, out, _ = accept("--teardown", *EXECUTE, "--run-id", "r1", "--expect", "21,23")
    assert "expected but not run: [23]" in out and summary_of(files, "r1")["expected_items"] == [21, 23]


def test_teardown_after_always_cleans_up_a_failed_round(env, files, accept):
    env.console.agent_text = "[echo] What is 17 + 25?"
    code, _, _ = accept(*ROUND, "--first-admin-login", "--run-id", "r1", "--teardown-after", "always")
    assert code == 1 and "lpcoa-acc-r1@example.com" not in env.idp.users


@pytest.mark.parametrize("number", sorted(items.TITLES))
def test_every_item_runs_on_its_own(env, files, accept, number):
    for prepare in PREPARED.get(number, []):
        getattr(env, prepare)()
    extra = ["--first-admin-login"] if number == items.FIRST_ADMIN else []
    code, out, _ = accept("--items", str(number), "--expect", str(number), *EXECUTE, *extra)
    assert code == 0, out
    run_id = next(path.name for path in pathlib.Path(files["evidence"]).iterdir())
    summary = summary_of(files, run_id)
    assert summary["expected_items"] == [number] and statuses(summary) == {number: "pass"}


@pytest.mark.parametrize("number", [items.BUILTIN_ADMIN, items.NEW_USER, items.DISABLE, items.MODEL, items.AGENT, items.DATA_PAGES])
def test_an_item_can_be_repeated_in_the_same_run(env, files, accept, number):
    env.ready_first_admin()
    env.ready_model()
    for attempt in (1, 2, 3):
        code, out, _ = accept("--items", str(number), "--expect", str(number), "--run-id", "again", *EXECUTE)
        assert code == 0, (attempt, out)
        assert result_of(files, "again", number)["attempt"] == attempt
    row = summary_of(files, "again")["items"][0]
    assert row["attempts"] == 3 and row["outcome"] == "pass on attempt 3 of 3" and row["evidence"].endswith("attempt-03")


def test_repeating_one_item_keeps_the_rest_of_the_round_in_the_summary(env, files, accept):
    env.console.agent_text = "I cannot answer."
    code, _, _ = accept(*ROUND, "--first-admin-login", "--run-id", "r1")
    assert code == 1 and statuses(summary_of(files, "r1"))[items.AGENT] == "fail"
    env.console.agent_text = "42"
    code, _, _ = accept("--items", str(items.AGENT), "--run-id", "r1", *EXECUTE)
    summary = summary_of(files, "r1")
    assert code == 0 and summary["ok"] is True
    row = next(row for row in summary["items"] if row["item"] == items.AGENT)
    assert row["outcome"] == "pass on attempt 2 of 2" and row["earlier_attempts"] == ["attempt 1: fail"]
    assert len([step for step in summary["steps"] if step["step"].startswith("identify")]) == 2  # 两次调用的步骤都在


def test_summary_alone_reads_the_disk_and_calls_nothing(env, files, accept):
    accept("--items", "21", *EXECUTE, "--run-id", "r1")
    before = (list(env.requests), list(env.aws))
    code, out, _ = accept("--summary", "--run-id", "r1", "--expect", "21", deps=False)
    assert code == 0 and "ALL EXPECTED ITEMS PASS" in out
    assert (env.requests, env.aws) == before
    code, _, _ = accept("--summary", "--run-id", "r1", deps=False)  # 默认针对十项：其余九项没跑
    assert code == 1 and summary_of(files, "r1")["not_run"] == sorted(set(items.TITLES) - {21})


def test_a_subset_is_not_a_passing_round_unless_it_was_the_intention(env, files, accept):
    code, out, _ = accept("--items", "21", *EXECUTE, "--run-id", "r1")
    assert code == 1 and "expected but not run" in out
    code, _, _ = accept("--items", "21", "--expect", "21", *EXECUTE, "--run-id", "r2")
    assert code == 0


def test_the_disable_item_waits_for_the_periodic_check_when_no_logout_notice_arrives(env, files, accept):
    """登出通知没到（或这个人当时没登录）：控制台最迟 15 分钟问一次身份源。"""
    env.idp.notifies_console = False
    code, out, _ = accept("--items", str(items.DISABLE), "--expect", str(items.DISABLE), *EXECUTE, "--run-id", "r1")
    result = result_of(files, "r1", items.DISABLE)
    assert code == 0, out
    assert 0 < result["highlights"]["seconds until the session was refused"] <= 900


def test_the_disable_item_fails_when_the_wait_is_shorter_than_the_check(env, files, accept):
    env.idp.notifies_console = False
    code, _, _ = accept("--items", str(items.DISABLE), "--expect", str(items.DISABLE), *EXECUTE, "--run-id", "r1", "--disable-wait-seconds", "120")
    assert code == 1
    assert {"after.session_refused", "after.credential_refused", "after.console_account_disabled"} <= set(failed(result_of(files, "r1", items.DISABLE)))


def test_the_disable_item_run_again_enables_the_account_it_left_disabled(env, files, accept):
    """重发临时密码不启用账号：上一次跑到停用的那个账号，再跑时由工具自己用 enable-user 启用。"""
    args = ("--items", str(items.DISABLE), "--expect", str(items.DISABLE), *EXECUTE, "--run-id", "r1")
    assert accept(*args)[0] == 0
    assert env.idp.users["lpcoa-acc-r1@example.com"]["enabled"] is False
    env.aws.clear()
    code, out, _ = accept(*args)
    assert code == 0, out
    invoked = [what.split()[-1] for kind, what in env.aws if kind == "lambda:Invoke"]
    assert invoked[:2] == ["add-user", "enable-user"] and invoked.count("enable-user") == 1


def test_an_account_that_is_enabled_is_not_enabled_again(env, files, accept):
    accept("--items", str(items.NEW_USER), "--expect", str(items.NEW_USER), *EXECUTE, "--run-id", "r1")
    assert "enable-user" not in [what.split()[-1] for kind, what in env.aws if kind == "lambda:Invoke"]


def test_state_holds_names_only(env, files, accept):
    accept("--items", "23,24", *EXECUTE, "--run-id", "r1")
    state = json.loads((pathlib.Path(files["evidence"]) / "r1" / "state.json").read_text())
    assert state["member"] == {"email": "lpcoa-acc-r1@example.com"}
    assert state["api_credentials"] and all(set(credential) == {"id", "name"} for credential in state["api_credentials"])
