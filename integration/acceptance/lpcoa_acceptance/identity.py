"""经网关调 COA 的工具时"这一次是替谁做的"：27 项的后一半。

规则在 ``coa/docs/cn/interfaces/mcp-service-identity.md`` 第 3a 节（Launchpad 一半见
``launchpad/docs/cn/interfaces/coa-delegation.md``）。三次调用都走控制台的"试调一个工具"
（``POST /api/tools/call``）：后端按当前登录的人决定带不带用户令牌，用的是 Agent 的一轮也用的那个函数，
请求同样经网关和拦截器到 COA 的专用服务。驱动自己拿不到那枚令牌（只有后端能用登录时留下的刷新令牌换），
所以不直接往网关发带令牌的请求。

| 谁调 | 规则 | 这里判定的 |
|---|---|---|
| 在 COA 里有授权的人（身份源的第一个管理员，`Admin` 组） | 按这个用户的授权执行 | 调用成功；COA 的审计行 `identity=user`，记的是他的邮箱和 `sub` |
| 没有任何 COA 授权的成员 | 拒绝，不降为服务身份 | 被拒，文字里有 `coa.identity.not_authorized`；审计行记的是他、`refused` |
| 内置管理员（不是身份源的账号，没有令牌） | 拒绝：数据只按本人读，没有服务身份后备 | 见下 |

审计行按内容认（邮箱、原因），不按先后：控制台不把这一次调用的 ``turn`` 还给调用者。

**内置管理员的那一次由谁拒，取决于网关上有没有拦截器**（部署和升级会挂上；``coa-delegation.md`` 第 4 节）。这一行
要保证的一直是同一件事：没带本人身份的调用读不到任何数据，被拒是因为“没有点名的人”，不是别的故障，而且没有按服务
身份替它执行。先读 ``GetGateway`` 认出是哪一种，两种各自只接受自己那一种答法：

| 网关 | 谁拒 | 控制台的答复 | COA 一侧 |
|---|---|---|---|
| 没挂拦截器 | COA 的专用服务 | 工具结果，被拒，文字里有 `coa.identity.no_user` | 审计行 `refused` / `user_token_missing`，没有身份、没有最终用户，自报的原因 `builtin_admin` |
| 挂着拦截器 | 拦截器（调用到不了 COA） | `gateway.data_identity_required`，原因 `builtin_admin`，文字里有 `coa_identity_required` | 这个工具自三次调用以来**没有**一行不带最终用户的审计行：既没有被它拒的，也没有按服务身份执行的 |

挂着拦截器时等的不是 COA 的拒绝——那样的调用经网关到不了它；COA 自己那道拒绝由没挂拦截器的环境、COA 的单元测试和
本机走查里“拦截器之后”的篡改担着。
"""

from __future__ import annotations

import datetime
import json
import os
from typing import Any

from coa_wiring import coa as coa_service
from coa_wiring import gateway as wiring_gateway
from coa_wiring import steps as wiring_steps

from .evidence import Item

#: 身份被拒时文字里的稳定代码；调用方按代码判断，不按整句。
NOT_AUTHORIZED = "coa.identity.not_authorized"
#: 没带用户令牌的调用被拒时的代码，和它在审计行里的原因（没有服务身份后备）。
NO_USER = coa_service.NO_USER_CODE
NO_USER_REASON = coa_service.NO_USER_AUDIT_REASON
#: 用户没有授权，或授权不允许这个工具。
NO_GRANT_REASONS = ("no_grant", "action_denied")
BUILTIN_ADMIN_REASON = "builtin_admin"
#: 网关上挂着拦截器时，没带本人身份的调用由它先拒。它的码，和控制台对“试调一个工具”的人的答复：
#: ``detail.reason`` 是拦截器说的原因词，``message`` 是它那段文字。
INTERCEPTOR_CODE = wiring_steps.INTERCEPTOR_NO_PERSON
CONSOLE_NO_PERSON = "gateway.data_identity_required"
#: 前两行审计到了之后，再等这么久看有没有“没带用户”的行晚到（挂着拦截器时等的是“没有”）。
SETTLE_SECONDS = 15
#: 三次调用都用这个工具：夹具里它没有参数、最便宜，接线工具的那一步刚以测试账号的身份调通过它。
#: 本机的真环境里只有 `query` 后面有东西接，那里换成 `query`（`end_user` 的 ``tool``）。
TOOL = "list_metrics"
#: 审计行里对上"哪一次调用"之后才看的字段。
SHOWN = ("tool", "namespace", "principal", "identity", "end_user_email", "caller_agent_id", "no_user_reason", "outcome", "reason")


def audit_record(message: str) -> dict[str, Any] | None:
    """一条日志消息里的那行审计记录；不是就返回 ``None``。

    专用服务写的是一行 JSON。不依赖平台怎样包装容器的输出：前面有别的字符、
    或者整行被包在另一层 JSON 的某个字符串字段里，都认。
    """
    decoder = json.JSONDecoder()
    position = message.find("{")
    while position != -1:
        try:
            document, _ = decoder.raw_decode(message, position)
        except ValueError:
            position = message.find("{", position + 1)
            continue
        if isinstance(document, dict):
            if document.get("event") == coa_service.AUDIT_EVENT:
                return document
            for value in document.values():
                if isinstance(value, str) and coa_service.AUDIT_EVENT in value:
                    inner = audit_record(value)
                    if inner is not None:
                        return inner
        return None
    return None


def _result(answer: Any) -> tuple[bool, str]:
    """控制台"试调一个工具"的应答 →（是不是被拒，文字）。应答不是工具结果时算被拒，文字里带上状态码。"""
    document = answer.json()
    if not isinstance(document, dict) or not isinstance(document.get("content"), list):
        return True, f"HTTP {answer.status} {answer.code or ''}".strip()
    text = "".join(str(part.get("text") or "") for part in document["content"] if isinstance(part, dict))
    return bool(document.get("isError")), text


def _refused_by_the_interceptor(answer: Any) -> dict[str, Any] | None:
    """控制台答的是“拦截器因为没有本人身份拒了这次调用”时，它说了什么：``{"status", "reason", "names_the_code"}``；
    不是这种答复就返回 ``None``。"""
    document = answer.json()
    if not isinstance(document, dict) or document.get("code") != CONSOLE_NO_PERSON:
        return None
    detail = document.get("detail") if isinstance(document.get("detail"), dict) else {}
    return {"status": answer.status, "reason": detail.get("reason"), "names_the_code": INTERCEPTOR_CODE in str(document.get("message") or "")}


def _names_nobody(line: dict[str, Any]) -> bool:
    """这行审计说明一次没有点名任何人的调用到了 COA：因为没带令牌被它拒了、调用方自报了“没有用户”的原因、
    按服务身份执行了，或者没有最终用户却做成了。（在认身份之前就被拒的行——停用、限额、数据域——不算：那时还没看是谁。）"""
    nobody = not line.get("end_user") and not line.get("end_user_email")
    return (line.get("reason") == NO_USER_REASON or bool(line.get("no_user_reason")) or line.get("identity") == "service"
            or (nobody and line.get("outcome") == "ok"))


def _brief(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{key: line.get(key) for key in SHOWN} for line in lines]


TRY_A_TOOL = "agents.deploy"  # launchpad/backend/app/core/route_policy.py: ("POST", "/api/tools/call")


def end_user(ctx: Any, it: Item, tool: str = TOOL) -> None:
    """27 项的后一半。``ctx`` 是 ``items.Context``；``tool`` 是三次调用用的工具（参数和期望取自夹具）。"""
    from . import idp  # noqa: PLC0415 - items 先引入本模块

    ids = ctx.ids
    with open(os.path.expanduser(ctx.args.fixture), encoding="utf-8") as handle:
        planned = wiring_steps.granted_calls(ids, json.load(handle), ctx.args.unpinned_namespace_id)
    call = next(entry for entry in planned if entry.label == f"ok.{tool}")
    name = ids.tool(tool)

    login, password, admin_email = ctx.first_admin()
    granted = ctx.new_console()
    signed = granted.sso_sign_in(idp.Account(login, password), ctx.issuer)
    it.require("end_user.the_first_administrator_is_signed_in_to_the_console", signed.kind == "console",
               {**signed.brief(), "hint": "the first administrator needs an approved console account: item 22"})
    member, _, row = ctx.ready_member("a")
    member_email = str(row["email"]).lower()
    builtin = ctx.admin()
    # 控制台的"试调一个工具"要"部署"权限（业务用户调不了：403 auth.permission_required，到不了 COA）。
    # 这里要看的是 COA 对一个没有授权的人怎么答，所以先给这个成员这一项权限。
    row = builtin.patch_user(row["id"], {"permissions": {TRY_A_TOOL: True}})
    it.require("user_without_a_grant.may_try_a_tool_in_the_console", (row.get("permissions") or {}).get(TRY_A_TOOL) is True, {TRY_A_TOOL: (row.get("permissions") or {}).get(TRY_A_TOOL)})
    # 第一个管理员在控制台里可能只是成员、没有这一项：只为这三次调用借给它，调完收回（记进结果）
    first = builtin.find_user(admin_email)
    lent = first is not None and first.get("role") != "admin" and (first.get("permissions") or {}).get(TRY_A_TOOL) is not True
    if lent and first is not None:
        builtin.patch_user(first["id"], {"permissions": {TRY_A_TOOL: True}})
        it.highlight("the first administrator's console account", f"had no {TRY_A_TOOL}: granted for the three calls and taken back afterwards")

    # 内置管理员的那一次由谁拒：看网关上有没有拦截器（只读）
    behind = wiring_steps.gateway_has_interceptor(wiring_gateway.find_gateway(ctx.deps.aws("bedrock-agentcore-control"), ids.gateway_name))
    it.highlight("the gateway carries the interceptor (who refuses a call that names nobody)", "yes: the interceptor" if behind else "no: COA's service")

    started = ctx.deps.now()
    try:
        refused, text = _result(granted.call_tool(name, call.arguments))
        missing = [value for value in call.contains if value not in text]
        it.check("user_with_a_grant.call_succeeds", not refused and bool(text) and not missing, {"refused": refused, "missing": missing, "text": text[:300]})
        refused, text = _result(member.call_tool(name, call.arguments))
        it.check("user_without_a_grant.call_is_refused", refused, {"refused": refused, "text": text[:300]})
        it.check("user_without_a_grant.refusal_names_the_code", NOT_AUTHORIZED in text, text[:300])
        answer = builtin.call_tool(name, call.arguments)
        refused, text = _result(answer)
        # 内置管理员不在身份源里，没有用户令牌：数据不按服务身份替它读
        it.check("no_user_token.call_is_refused", refused, {"refused": refused, "text": text[:300]})
        if behind:
            said = _refused_by_the_interceptor(answer)
            it.check("no_user_token.refusal_names_the_code",
                     said is not None and said["names_the_code"] and said["reason"] == BUILTIN_ADMIN_REASON,
                     {"expected": f"{CONSOLE_NO_PERSON}, reason {BUILTIN_ADMIN_REASON}, the text names {INTERCEPTOR_CODE}", "answered": said or text[:300]})
        else:
            it.check("no_user_token.refusal_names_the_code", NO_USER in text, text[:300])
    finally:
        # 借给测试成员的那一项也收回：后面的项（37）要看"新批准的成员不能建 Agent"
        taken = ctx.admin().patch_user(row["id"], {"permissions": {TRY_A_TOOL: False}})
        it.check("user_without_a_grant.the_permission_is_taken_back", (taken.get("permissions") or {}).get(TRY_A_TOOL) is False,
                 {TRY_A_TOOL: (taken.get("permissions") or {}).get(TRY_A_TOOL)})
        if lent and first is not None:
            back = ctx.admin().patch_user(first["id"], {"permissions": {TRY_A_TOOL: False}})
            it.check("end_user.the_first_administrators_permission_is_taken_back", (back.get("permissions") or {}).get(TRY_A_TOOL) is False,
                     {TRY_A_TOOL: (back.get("permissions") or {}).get(TRY_A_TOOL)})

    # COA 自己记下的：专用 runtime 日志组里这三次调用的审计行
    logs = ctx.deps.aws("logs")
    since = started - datetime.timedelta(seconds=5)
    lines: list[dict[str, Any]] = []
    of_admin: list[dict[str, Any]] = []
    of_member: list[dict[str, Any]] = []
    of_nobody: list[dict[str, Any]] = []
    #: 这个工具自三次调用以来，说明“一次没点名任何人的调用到了 COA”的行
    without_a_user: list[dict[str, Any]] = []

    def arrived() -> bool:
        messages = coa_service.audit_lines(logs, ids.runtime_log_group, since, [tool])
        lines[:] = [record for record in map(audit_record, messages) if record is not None and record.get("tool") == tool]
        of_admin[:] = [line for line in lines if str(line.get("end_user_email") or "").lower() == admin_email]
        of_member[:] = [line for line in lines if str(line.get("end_user_email") or "").lower() == member_email]
        of_nobody[:] = [line for line in lines if line.get("no_user_reason") == BUILTIN_ADMIN_REASON]
        without_a_user[:] = [line for line in lines if _names_nobody(line)]
        return bool(of_admin and of_member and (behind or of_nobody))

    took = ctx.poll(arrived, ctx.args.audit_wait_seconds, 5)
    if behind:
        it.highlight("seconds until COA's audit lines of the two users' calls were in the log", took)
        # 内置管理员那一次是三次里最后发的：前两行到了之后再等一小段，它要是到了 COA，这一行也该到了
        ctx.poll(lambda: arrived() and bool(without_a_user), SETTLE_SECONDS, 5)
    else:
        it.highlight("seconds until COA's audit lines of the three calls were in the log", took)
    it.save_json("audit-lines.json", _brief(lines))

    def subject(email: str) -> str | None:
        return (ctx.directory.get_user(email) or {}).get("id")

    for label, mine, email in (("user_with_a_grant", of_admin, admin_email), ("user_without_a_grant", of_member, member_email)):
        # 认这一行靠的是邮箱（验过的令牌里的）；下面看的是这一行其余的字段
        it.check(f"{label}.audit_line_names_the_user", bool(mine) and all(line.get("identity") == "user" for line in mine),
                 _brief(mine) or {"lines of this tool since the calls": _brief(lines)})
        known = subject(email)  # 身份源给这个账号的 id，就是令牌的 sub；管理函数不认识这个地址时只看"有没有"
        it.check(f"{label}.audit_line_names_the_users_subject",
                 bool(mine) and all(line.get("end_user") == known if known else bool(line.get("end_user")) for line in mine),
                 {"compared with the provider's id of the account": bool(known), "lines": len(mine)})
    it.check("user_with_a_grant.carried_out_on_the_service_identitys_channel",
             bool(of_admin) and all((line.get("principal"), line.get("namespace"), line.get("outcome")) == (ids.principal, ids.namespace_id, "ok") for line in of_admin),
             _brief(of_admin))
    it.check("user_without_a_grant.audit_line_says_refused_for_want_of_a_grant",
             bool(of_member) and all(line.get("outcome") == "refused" and line.get("reason") in NO_GRANT_REASONS for line in of_member), _brief(of_member))
    if behind:
        # 拦截器拒的调用到不了 COA：既没有“被 COA 拒”的行，也没有按服务身份执行的行。前两个人的行在，说明读到的是这段时间的日志
        it.check("no_user_token.coa_has_no_line_of_a_call_that_names_nobody", bool(of_admin and of_member) and not without_a_user,
                 {"lines of this tool since the calls that show a call for nobody reached COA": _brief(without_a_user),
                  "lines of the two users (they show the log was read)": len(of_admin) + len(of_member)})
    else:
        it.check("no_user_token.audit_line_says_refused_for_naming_nobody",
                 bool(of_nobody) and all(not line.get("identity") and not line.get("end_user") and not line.get("end_user_email")
                                         and (line.get("principal"), line.get("outcome"), line.get("reason")) == (ids.principal, "refused", NO_USER_REASON)
                                         for line in of_nobody),
                 _brief(of_nobody) or {"lines of this tool since the calls": _brief(lines)})
    it.observe("the calling side's own label on the lines of these calls (verified by nothing)", sorted({str(line.get("caller_agent_id")) for line in of_admin + of_member + of_nobody}))
    it.highlight("not covered here", "a user whose grant is narrowed to some tables or metrics (COA's own acceptance), and an agent's turn (the full-chain item)")
