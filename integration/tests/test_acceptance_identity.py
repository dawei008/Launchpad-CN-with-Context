"""27 项的后一半（这一次是替谁做的）：审计行怎么认、晚到怎么等、别人的行不算、驱动认的字面在两边源码里还在。"""

from __future__ import annotations

import json
import pathlib

import acceptance_fakes as fakes
import pytest
from acceptance_support import EXECUTE, failed, result_of

from lpcoa_acceptance import identity, items

REPO = pathlib.Path(__file__).resolve().parents[2]
LINE = {"event": "mcp_service_call", "tool": "list_metrics", "identity": "user", "end_user_email": "someone@example.com", "outcome": "ok"}
ONLY = ("--items", str(items.COA_TOOLS), "--expect", str(items.COA_TOOLS), "--run-id", "r1", *EXECUTE)


@pytest.mark.parametrize("message", [
    json.dumps(LINE),
    "2026-12-01T08:00:02.123Z " + json.dumps(LINE),
    "[INFO] {not json} " + json.dumps(LINE) + "\n",
    json.dumps({"log": json.dumps(LINE), "stream": "stdout", "time": "2026-12-01T08:00:02Z"}),
    json.dumps({"level": "info", "message": "x " + json.dumps(LINE)}),
], ids=["the line itself", "after a timestamp", "after something in braces", "inside another JSON document", "inside a field, after text"])
def test_the_audit_line_is_found_however_the_platform_wraps_it(message):
    assert identity.audit_record(message) == LINE


@pytest.mark.parametrize("message", [
    "", "mcp_service_call tool=list_metrics", json.dumps({"event": "mcp_tool_invocation", "tool": "list_metrics"}),
    json.dumps({"event": "something_else", "detail": "no mcp_service_call here"}), json.dumps(["mcp_service_call"]), '{"event": "mcp_service_call", ',
], ids=["empty", "not JSON", "another event", "the name inside another event's text", "a list", "cut off"])
def test_what_is_not_an_audit_line_is_not_taken_for_one(message):
    assert identity.audit_record(message) is None


def test_lines_that_arrive_late_are_waited_for(env, files, accept, monkeypatch):
    env.ready_first_admin()
    answer, asked = env.stores.filter_log_events, []

    def late(**kwargs):
        asked.append(kwargs["startTime"])
        return answer(**kwargs) if len(asked) > 3 else {"events": []}

    monkeypatch.setattr(env.stores, "filter_log_events", late)
    code, out, _ = accept(*ONLY)
    result = result_of(files, "r1", items.COA_TOOLS)
    assert code == 0 and len(set(asked)) == 1, out
    assert result["highlights"]["seconds until COA's audit lines of the two users' calls were in the log"] == 15.0


def test_the_wait_ends_and_says_which_lines_it_saw(env, files, accept):
    env.ready_first_admin()
    env.audit_names_the_user = False  # 两个人的行到了，但认不出是谁的
    code, _, _ = accept(*ONLY, "--audit-wait-seconds", "20")
    result = result_of(files, "r1", items.COA_TOOLS)
    assert code == 1 and "user_with_a_grant.audit_line_names_the_user" in failed(result)
    assert result["highlights"]["seconds until COA's audit lines of the two users' calls were in the log"] is None
    seen = next(check for check in result["checks"] if check["name"] == "user_with_a_grant.audit_line_names_the_user")["detail"]
    assert len(seen["lines of this tool since the calls"]) >= 2  # 没认出来时把窗口里这个工具的行都列出来


def test_other_peoples_lines_and_older_lines_do_not_count(env, files, accept):
    env.ready_first_admin()
    stamp = int(env.clock.now().timestamp() * 1000) + 600_000  # 落在这次调用的时间窗里（假的日志只按"不早于"过滤）

    def line(at: int, **fields) -> dict:
        return {"timestamp": at, "message": json.dumps({"event": "mcp_service_call", "tool": "list_metrics", "principal": fakes.PRINCIPAL, **fields})}

    env.wiring.audit += [
        # 别人这时候也在用：另一个用户被拒、另一个工具
        line(stamp, identity="user", end_user="sub-x", end_user_email="someone-else@example.com", outcome="refused", reason="no_grant"),
        {"timestamp": stamp, "message": json.dumps({"event": "mcp_service_call", "tool": "query", "identity": "service", "no_user_reason": "builtin_admin",
                                                    "outcome": "refused", "reason": "busy", "note": "asked right after list_metrics"})},
        # 一小时前的：一次没点名任何人的调用，不在这次的时间窗里
        line(stamp - 4_200_000, identity="service", no_user_reason="builtin_admin", outcome="refused", reason="disabled"),
        {"timestamp": stamp, "message": "mcp_service_call but not a line this driver can read"},
    ]
    code, out, _ = accept(*ONLY)
    assert code == 0, out
    saved = json.loads(next((pathlib.Path(files["evidence"]) / "r1" / f"item{items.COA_TOOLS}").rglob("audit-lines.json")).read_text())
    assert {row["end_user_email"] for row in saved} >= {"someone-else@example.com", fakes.FIRST_ADMIN_EMAIL}  # 证据里留着看到的每一行


def test_no_token_and_no_address_of_the_user_reach_the_evidence_beyond_the_address(env, files, accept):
    """这一半不经手任何令牌：证据里只有邮箱、原因和结果。"""
    env.ready_first_admin()
    assert accept(*ONLY)[0] == 0
    folder = pathlib.Path(files["evidence"]) / "r1" / f"item{items.COA_TOOLS}"
    text = "".join(path.read_text() for path in folder.rglob("*.json"))
    assert "coa/user-token" not in text and "caller_turn" not in text and "end_user_email" in text
    assert not env.idp.tokens


def test_the_item_needs_the_first_administrator_and_says_so(env, files, accept):
    code, out, err = accept(*ONLY, environ={})
    assert code == 2 and "E2E_ADMIN_USER" in out + err
    code, _, _ = accept(*ONLY)  # 给了口令，但它在控制台里还没有账号
    result = result_of(files, "r1", items.COA_TOOLS)
    assert code == 1 and failed(result)[-1] == "end_user.the_first_administrator_is_signed_in_to_the_console"
    assert "coa_wiring.exit_status" not in failed(result)  # 前一半照常做完、照常记


def test_the_three_calls_go_through_the_console_and_nothing_is_changed_in_coa(env, files, accept):
    env.ready_first_admin()
    before = list(env.wiring.changes)
    assert accept(*ONLY)[0] == 0
    calls = [(method, url) for method, url in env.requests if url.endswith("/api/tools/call")]
    assert calls == [("POST", f"{fakes.CONSOLE}/api/tools/call")] * 3 and env.wiring.changes == before
    assert ("logs:FilterLogEvents", fakes.wiring_fakes.IDS.runtime_log_group) in env.aws


def test_the_literals_of_the_contract_the_driver_relies_on():
    def source(*parts: str) -> str:
        return REPO.joinpath(*parts).read_text(encoding="utf-8")

    end_user = source("coa", "packages", "mcp-server", "src", "coa_mcp", "end_user.py")
    assert 'CODE_PREFIX = "coa.identity."' in end_user and 'NOT_AUTHORIZED_CODE = f"{CODE_PREFIX}not_authorized"' in end_user
    assert identity.NOT_AUTHORIZED == "coa.identity.not_authorized"
    # 没带用户令牌的调用被拒（没有服务身份后备）：代码和审计行里的原因
    assert 'NO_USER_CODE = f"{CODE_PREFIX}no_user"' in end_user and identity.NO_USER == "coa.identity.no_user"
    assert f'NO_USER_REASON = "{identity.NO_USER_REASON}"' in end_user and "raise no_user_refusal(caller_ref.no_user_reason)" in end_user
    service = source("coa", "packages", "mcp-server", "src", "coa_mcp", "service_tools.py")
    for literal in ('AUDIT_EVENT = "mcp_service_call"', "principal=config.principal,", "identity=None if identity is None else identity.kind,",
                    "end_user=None if user is None else user.sub,", "end_user_email=None if user is None else user.email,",
                    "caller_agent_id=caller_ref.agent_id,", "no_user_reason=_no_user_reason(identity, caller_ref, reason),"):
        assert literal in service, literal
    documented = source("coa", "docs", "cn", "interfaces", "mcp-service-identity.md")
    assert "One JSON line per tool call on a service runtime, event `mcp_service_call`" in documented
    for reason in identity.NO_GRANT_REASONS:
        assert f"`{reason}`" in documented
    delegation = source("launchpad", "backend", "app", "services", "coa_delegation.py")
    assert f'REASON_BUILTIN_ADMIN = "{identity.BUILTIN_ADMIN_REASON}"' in delegation
    tools = source("launchpad", "backend", "app", "routers", "tools.py")
    assert '@router.post("/tools/call")' in tools and "coa_delegation.is_coa_tool(req.name)" in tools
    assert "name: str\n    arguments: dict[str, Any]" in tools
    assert "coa_delegation.for_hub_call(" in source("launchpad", "backend", "app", "services", "mcp_client.py")


def test_without_the_providers_id_the_subject_only_has_to_be_there(env, files, accept):
    """管理函数不认识这个地址（或不答 id）时，审计行里的 sub 只看有没有，这一条不因此变红。"""
    env.ready_first_admin()
    env.idp.get_user_gives_the_id = False
    env.audit_subject = "some-subject-the-driver-cannot-compare"
    code, out, _ = accept(*ONLY)
    assert code == 0, out


def test_an_answer_that_is_no_tool_result_passes_for_nothing(env, files, accept):
    """控制台答的是错误（网关拒绝、令牌换不出来）：不算成功，也不算"COA 拒绝了这个用户"。"""
    env.ready_first_admin()
    env.console.tool_call_error = (503, "coa.delegation_misconfigured")
    code, _, _ = accept(*ONLY, "--audit-wait-seconds", "10")
    result = result_of(files, "r1", items.COA_TOOLS)
    assert code == 1 and {"user_with_a_grant.call_succeeds", "user_without_a_grant.refusal_names_the_code",
                          "no_user_token.refusal_names_the_code", "user_with_a_grant.audit_line_names_the_user"} <= set(failed(result))
    shown = next(check for check in result["checks"] if check["name"] == "user_with_a_grant.call_succeeds")["detail"]
    assert shown["text"] == "HTTP 503 coa.delegation_misconfigured"


# ---- 网关上挂着拦截器（部署和升级会挂上） ----
#
# 内置管理员那一次保证的：没带本人身份的调用读不到数据，被拒是因为没有点名的人（稳定的码），COA 没有按服务身份
# 替它执行。调用到不了 COA，这三条由下面的核对担着：控制台的答复是拦截器的拒绝、原因是 builtin_admin；COA 一侧
# 这段时间没有任何一行说明“一次没点名任何人的调用到了它那里”。没挂拦截器的网关上这一项不往下判（最后一条用例）。


@pytest.fixture
def behind(env):
    env.ready_first_admin()
    assert env.wiring.interceptor_attached  # 假环境默认就是部署出来的样子
    return env


def checks_of(files) -> dict:
    return {check["name"]: check for check in result_of(files, "r1", items.COA_TOOLS)["checks"]}


def passed(checks: dict, *names: str) -> bool:
    return all(checks[name]["status"] == "pass" for name in names)


#: 网关说挂着、函数却不在请求路径上时，前一半（接线工具的 smoke-granted）那条不带令牌的直连调用也到了 COA
NOT_IN_PATH = {"without_user.refused", "coa_wiring.exit_status",
               "no_user_token.refusal_names_the_code", "no_user_token.coa_has_no_line_of_a_call_that_names_nobody"}


def test_behind_the_interceptor_the_built_in_administrator_is_refused_by_it_and_coa_has_no_line(behind, files, accept):
    code, out, _ = accept(*ONLY)
    assert code == 0, out
    result, checks = result_of(files, "r1", items.COA_TOOLS), checks_of(files)
    assert result["highlights"]["the gateway carries the interceptor (who refuses a call that names nobody)"] == "yes: the interceptor"
    # 过了的那一条记的是看到了什么，不是没挂时才该说的话
    carried = checks["gateway.carries_the_interceptor"]
    assert carried["status"] == "pass" and "no interceptor" not in json.dumps(carried["detail"]), carried
    assert passed(checks, "no_user_token.call_is_refused", "no_user_token.refusal_names_the_code",
                  "no_user_token.coa_has_no_line_of_a_call_that_names_nobody")
    # 两个用户的那两次照旧：经拦截器到了 COA，按本人记
    assert passed(checks, "user_with_a_grant.audit_line_names_the_user", "user_without_a_grant.audit_line_says_refused_for_want_of_a_grant")
    lines = [json.loads(event["message"]) for event in behind.wiring.audit]
    assert lines and not [line for line in lines if identity._names_nobody(line)]  # 到了 COA 的调用都是某个人的
    assert ("client", "bedrock-agentcore-control") in behind.aws
    # 前两行到了之后还等了一小段，看有没有晚到的
    assert result["highlights"]["seconds until COA's audit lines of the two users' calls were in the log"] is not None


def test_without_the_interceptor_the_item_stops_and_says_what_is_missing(env, files, accept):
    """没挂拦截器的网关上谁也读不了数：后端不换任何人的令牌，COA 以 ``interceptor_missing`` 拒。这一项不拿三次必然
    被拒的调用去判，先说网关上缺什么、怎么挂。"""
    env.ready_first_admin()
    env.wiring.interceptor_attached = False
    code, out, _ = accept(*ONLY)
    result, checks = result_of(files, "r1", items.COA_TOOLS), checks_of(files)
    assert code == 1 and result["status"] == "fail", out
    assert result["highlights"]["the gateway carries the interceptor (who refuses a call that names nobody)"] == "no"
    missing = checks["gateway.carries_the_interceptor"]
    assert missing["status"] == "fail" and "attach-interceptor.sh" in json.dumps(missing["detail"])
    assert identity.INTERCEPTOR_MISSING_REASON in json.dumps(missing["detail"])
    # 停在这里：三次调用一次也没有发
    assert not [name for name in checks if name.startswith(("user_with", "user_without", "no_user_token"))]
    assert not [url for _, url in env.requests if url.endswith("/api/tools/call")]


def test_without_the_interceptor_the_console_would_have_answered_with_the_reason(env):
    """上面那条“停下”依据的事实，假环境也照产品的样子答：没挂拦截器时有授权的人经控制台调数据工具，被 COA 按
    没带令牌拒绝，审计行里是后端说的原因。"""
    env.ready_first_admin()
    env.wiring.interceptor_attached = False
    before = len(env.wiring.audit)
    answer = env.tool_for({"email": fakes.FIRST_ADMIN_EMAIL}, "coa___list_metrics", {})
    assert answer["isError"] and "coa.identity.no_user" in answer["content"][0]["text"]
    (line,) = [json.loads(event["message"]) for event in env.wiring.audit[before:]]
    assert (line["outcome"], line["no_user_reason"], line.get("end_user_email")) == ("refused", "interceptor_missing", None)


@pytest.mark.parametrize("flaw, expected", [
    # 后端把拦截器的拒绝对外答成 400 gateway.rpc_error
    (lambda env: setattr(env.console, "names_the_interceptors_reason", False), {"no_user_token.refusal_names_the_code"}),
    # 拒是拒了，原因不是“内置管理员”（后端没说原因、说了别的原因）
    (lambda env: setattr(env, "hub_states_for_the_builtin_admin", None), {"no_user_token.refusal_names_the_code"}),
    (lambda env: setattr(env, "hub_states_for_the_builtin_admin", "token_unavailable"), {"no_user_token.refusal_names_the_code"}),
    # 网关说挂着，函数却不在请求路径上：调用到了 COA，是它拒的
    (lambda env: setattr(env.wiring, "interceptor_in_path", False), NOT_IN_PATH),
    # 同上，而且 COA 按服务身份替它执行了
    (lambda env: (setattr(env.wiring, "interceptor_in_path", False), setattr(env, "coa_answers_without_a_user", True)),
     NOT_IN_PATH | {"no_user_token.call_is_refused"}),
], ids=["the console still answers gateway.rpc_error", "no reason stated", "another reason", "the interceptor is not in the path",
        "not in the path and COA answers for nobody"])
def test_behind_the_interceptor_each_way_the_refusal_can_be_wrong_is_caught(behind, files, accept, flaw, expected):
    flaw(behind)
    code, _, _ = accept(*ONLY, "--audit-wait-seconds", "20")
    assert code == 1 and set(failed(result_of(files, "r1", items.COA_TOOLS))) == expected


def test_behind_the_interceptor_a_line_for_nobody_that_arrives_late_is_still_found(behind, files, accept, monkeypatch):
    """前两行先到，“没点名任何人”的那一行晚 10 秒到：等的那一小段里它到了，这一项不过。"""
    behind.wiring.interceptor_in_path = False
    answer, asked = behind.stores.filter_log_events, []

    def late(**kwargs):
        asked.append(behind.clock.now())
        events = answer(**kwargs)["events"]
        hide = (behind.clock.now() - asked[0]).total_seconds() < 10
        return {"events": [e for e in events if not (hide and json.loads(e["message"]).get("reason") == "user_token_missing")]}

    monkeypatch.setattr(behind.stores, "filter_log_events", late)
    code, _, _ = accept(*ONLY)
    assert code == 1 and "no_user_token.coa_has_no_line_of_a_call_that_names_nobody" in failed(result_of(files, "r1", items.COA_TOOLS))
    assert len(asked) >= 3


def test_behind_the_interceptor_lines_refused_before_anybody_is_looked_at_are_not_taken_for_a_call_for_nobody(behind, files, accept):
    """别人这时候被限额、停用挡住的行没有最终用户（专用服务还没看是谁）：它们不说明有调用绕过了拦截器。"""
    stamp = int(behind.clock.now().timestamp() * 1000) + 600_000
    behind.wiring.audit += [{"timestamp": stamp, "message": json.dumps({
        "event": "mcp_service_call", "tool": "list_metrics", "principal": fakes.PRINCIPAL, "outcome": "refused", "reason": reason})}
        for reason in ("rate_minute", "disabled", "namespace_not_pinned")]
    code, out, _ = accept(*ONLY)
    assert code == 0, out


def test_the_no_line_check_reads_each_kind_of_line():
    nobody = {"event": "mcp_service_call", "tool": "list_metrics", "outcome": "refused"}
    assert identity._names_nobody({**nobody, "reason": "user_token_missing", "no_user_reason": "builtin_admin"})
    assert identity._names_nobody({**nobody, "reason": "disabled", "no_user_reason": "system_task"})  # 调用方自报了“没有用户”
    assert identity._names_nobody({**nobody, "outcome": "ok", "identity": "service"})
    assert identity._names_nobody({**nobody, "outcome": "ok"})
    assert not identity._names_nobody({**nobody, "reason": "rate_minute"})
    assert not identity._names_nobody({**nobody, "reason": "no_grant", "identity": "user", "end_user": "s", "end_user_email": "a@example.com"})
    assert not identity._names_nobody({**nobody, "outcome": "ok", "identity": "user", "end_user": "s", "end_user_email": "a@example.com"})


def test_the_consoles_answer_the_driver_reads_is_the_one_the_backend_gives():
    """驱动认的码和字段在后端的源码里还在；拦截器的码和内置管理员的原因词两边一致。"""
    client = REPO.joinpath("launchpad", "backend", "app", "services", "mcp_client.py").read_text(encoding="utf-8")
    assert f'CODE_DATA_IDENTITY_REQUIRED = "{identity.CONSOLE_NO_PERSON}"' in client
    assert 'detail: dict[str, Any] = {"reason": reason, "tool": tool}' in client
    core = REPO.joinpath("launchpad", "backend", "app", "policy", "interceptor", "core.py").read_text(encoding="utf-8")
    assert f'COA_IDENTITY_REQUIRED = "{identity.INTERCEPTOR_CODE}"' in core
    assert f'"{identity.BUILTIN_ADMIN_REASON}"' in core
