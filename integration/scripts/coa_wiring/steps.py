"""接线的每一步。每个函数往 ``Report`` 里写检查和数据，不打印、不退出。

共同的规矩：

- 先解析并核对网关和 runtime（只读）；前置检查有一项不过，就不往下做。
- 演练模式（默认）只做只读的控制面读取，然后把执行模式会做的事列进 ``planned``；
  不建、不改、不删，也不经网关发工具调用（工具调用会计数、会留审计行）。
- 会临时改 COA 状态的步骤（限额、切断开关）一律在 ``finally`` 里恢复。
"""

from __future__ import annotations

import base64
import datetime
import json
import re
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from . import coa, gateway, guard
from .console import ConsoleClient, check_base_url, record_tools
from .guard import Identifiers, Refused
from .mcp import CallResult, McpClient
from .report import Report, utc_text

APPROVED = "APPROVED"
TOOL_AGENT = "coa-wiring"  # 本工具直接经网关发的调用自报的 agentId
_HEAD = 200


@dataclass
class Deps:
    """这一步要用的客户端和时钟。单元测试里全部换成桩。"""

    control: Any
    sts: Any
    lambda_: Any
    dynamodb: Any
    logs: Any
    ssm: Any
    iam: Any
    mcp: Callable[[str], McpClient]
    console: Callable[[str, str, str], ConsoleClient]
    #: （控制台地址，CA 文件，工作区）→ 一个能经身份源登录控制台并“试调一个工具”的账号（``sso.SignedInUser``）。
    sso: Callable[[str, str, str], Any]
    now: Callable[[], datetime.datetime]
    monotonic: Callable[[], float]
    sleep: Callable[[float], None]
    log: Callable[[str], None] = field(default=lambda message: None)
    #: 一个不存在的命名空间 ID（check-pin 用）：随机 UUID。
    new_namespace_id: Callable[[], str] = field(default=lambda: str(uuid.uuid4()))


@dataclass
class Resolved:
    gateway: dict[str, Any]
    runtime: dict[str, Any]
    target: dict[str, Any] | None
    settings: dict[str, Any] | None
    #: 主体的控制项（``coa.ControlTable.control()``）；没给 ``--principal`` 的步骤里是 ``None``。
    control: dict[str, Any] | None = None

    @property
    def gateway_id(self) -> str:
        return str(self.gateway["gatewayId"])


#: 网关上挂着 Launchpad 的拦截器时，没带主体令牌的数据调用由它先拒，拒绝的文字以这个码开头（Launchpad 的主体契约
#: 修订 17、18）。这样的调用到不了 COA：COA 不计数，也没有审计行。
INTERCEPTOR_NO_PERSON = "coa_identity_required"
BEHIND_INTERCEPTOR = "网关上挂着拦截器：没带主体令牌的调用被它先拒，到不了 COA"
#: 拦截器说明原因的那个词（``coa_identity_required: no data was read (reason: <词>). …``）。本工具直接经网关发的调用
#: 不带主体令牌，在拦截器那里的原因是“没有说明替谁发出”。
INTERCEPTOR_NO_PRINCIPAL = "no_principal"
_INTERCEPTOR_REFUSAL = re.compile(r"(?<![\w.])coa_identity_required: no data was read \(reason: ([a-z][a-z0-9_]{0,31})\)")
INTERCEPTOR_EXPECTED = f"被拦截器拒绝：文字包含 {INTERCEPTOR_NO_PERSON!r} 和 (reason: {INTERCEPTOR_NO_PRINCIPAL})"


def gateway_has_interceptor(gateway: dict[str, Any]) -> bool:
    """``GetGateway`` 的应答说这个网关上挂着拦截器（``interceptorConfigurations`` 非空）。"""
    return bool(gateway.get("interceptorConfigurations"))


def behind_interceptor(resolved: "Resolved") -> bool:
    """这个网关上有没有挂拦截器。挂着时，直接经网关、不带主体令牌的调用验的是拦截器的拒绝，不是 COA 的；
    按本人读数据的那一半只有经控制台才做得了。"""
    return gateway_has_interceptor(resolved.gateway)


# ---- 共同的前置：解析和核对 ---------------------------------------------------------------


def resolve(ids: Identifiers, deps: Deps, report: Report, *, expect_pinned: bool = True) -> Resolved:
    """只读：操作者、网关、runtime、目标。查到的网关在拒绝名单里就抛 ``Refused``。

    ``expect_pinned`` 为假时不核对“专用服务现在开放的数据域里有 ``--namespace-id``”：写入和核对数据域的步骤
    自己下这个结论。
    """
    caller = deps.sts.get_caller_identity()
    report.data["operator"] = caller.get("Arn")
    report.equal("operator.account", ids.account_id, caller.get("Account"), "操作者与 runtime 应当在同一个账号")

    found = gateway.find_gateway(deps.control, ids.gateway_name)
    checks = guard.gateway_checks(ids, found)
    report.extend(checks)
    guard.enforce(checks)
    url = str(found.get("gatewayUrl") or "")
    report.equal("gateway.status", gateway.READY, found.get("status"))
    report.check(
        "gateway.url",
        url.startswith(f"https://{found['gatewayId']}.") and ".amazonaws.com.cn/" in url,
        expected="https://<网关 ID>.….amazonaws.com.cn/mcp",
        actual=url,
    )
    mcp_config = (found.get("protocolConfiguration") or {}).get("mcp") or {}
    report.data["gateway"] = {
        "gatewayId": found["gatewayId"],
        "name": found.get("name"),
        "status": found.get("status"),
        "roleArn": found.get("roleArn"),
        "gatewayUrl": url,
        "authorizerType": found.get("authorizerType"),
        "mcpSessionsConfigured": bool(mcp_config.get("sessionConfiguration")),
    }

    runtime = deps.control.get_agent_runtime(agentRuntimeId=ids.runtime_id)
    report.equal("runtime.arn", ids.runtime_arn, runtime.get("agentRuntimeArn"))
    report.equal("runtime.status", gateway.READY, runtime.get("status"))
    report.equal("runtime.protocol", "MCP", (runtime.get("protocolConfiguration") or {}).get("serverProtocol"))
    settings = coa.runtime_settings(runtime)
    control = coa.ControlTable(deps.dynamodb, ids.rate_table, ids.principal).control() if ids.principal is not None else None
    if settings is None:
        report.skip("runtime.settings", "控制面没有返回 runtime 的环境变量，主体和计数表没法与 runtime 的配置核对")
    else:
        report.equal("runtime.rate_table", ids.rate_table, settings["rateTable"])
        if ids.principal is not None:
            report.equal("runtime.principal", ids.principal, settings["principal"])
    if control is not None:
        report.data["pin"] = {
            "controlItem": control["namespaces"],
            "controlItemMalformed": control["namespacesMalformed"],
            "setAt": control["namespacesSetAt"],
            "setBy": control["namespacesSetBy"],
        }
    if expect_pinned and ids.namespace_id is not None:
        if control is None:
            report.skip("runtime.namespace_pinned", "读不到专用服务开放的数据域：它在控制项里，要给 --principal 才能读")
        else:
            report.check(
                "runtime.namespace_pinned",
                ids.namespace_id in control["namespaces"],
                expected=ids.namespace_id,
                actual=control["namespaces"],
                detail=(
                    f"--namespace-id（部署输入里的 LPCOA_NAMESPACE_ID）给的数据域 {ids.namespace_id} 不在现在开放给 Agent 的数据域里"
                    f"（现在开放的见 actual）。开放的数据域在控制项里：没有就{PIN_HINT}；那条运维命令写入之后开放的只有它一个，"
                    "别的数据域还要开放着就用控制台。或者把输入换成一个已经开放的数据域"
                ),
            )
    report.data["runtime"] = {
        "runtimeId": ids.runtime_id,
        "status": runtime.get("status"),
        "version": runtime.get("agentRuntimeVersion"),
        "settings": settings,
    }

    if control is not None:
        _caller_role_checks(ids, deps, report, found, control)

    listed = gateway.list_targets(deps.control, found["gatewayId"])
    report.data["targets"] = [{"name": item.get("name"), "status": item.get("status")} for item in listed]
    match = next((item for item in listed if item.get("name") == ids.target_name), None)
    target = None
    if match is not None:
        target = deps.control.get_gateway_target(gatewayIdentifier=found["gatewayId"], targetId=match["targetId"])
    report.data["target"] = gateway.target_summary(target) if target else None
    return Resolved(found, runtime, target, settings, control)


def _caller_role_checks(ids: Identifiers, deps: Deps, report: Report, found: dict[str, Any], control: dict[str, Any]) -> None:
    """只读：COA 的资源策略放行的，是不是这个网关**现在的**角色。

    网关角色被同名重建之后，策略里的放行认的还是旧角色；调用暂时还通，只是因为角色自己的
    身份策略里有调用权限。所以每次重建 Launchpad 的网关角色，COA 一侧都要重新 put、verify、enable。
    这里从三处核对：COA 的 verify 记下的角色、verify 的时间与角色的创建时间、两份策略文档里放行的主体。
    """
    redo = "不过时：COA 一侧对这个 runtime 重新 put、verify、enable（cn_service_runtime_policy.py），再回来"
    role_arn = str(found.get("roleArn") or "")
    report.equal("caller_role.verified_for_gateway_role", role_arn, control["verifiedCallerRoleArn"], redo)
    created = deps.iam.get_role(RoleName=role_arn.rsplit("/", 1)[-1])["Role"]["CreateDate"]
    verified_at = control["verifiedAt"]
    report.check(
        "caller_role.verified_after_role_creation",
        verified_at is not None and verified_at >= created.timestamp(),
        expected=f"verify 的时间不早于角色的创建时间 {utc_text(created)}",
        actual=utc_text(datetime.datetime.fromtimestamp(verified_at, datetime.UTC)) if verified_at is not None else None,
        detail="角色是在 verify 之后建的，说明它被重建过。" + redo,
    )
    allowed = {}
    for label, resource in (("runtime", ids.runtime_arn), ("endpoint", ids.runtime_endpoint_arn)):
        allowed[label] = coa.allowed_principals(deps.control, resource)
        report.equal(f"resource_policy.{label}_allows_gateway_role", [role_arn], allowed[label], redo)
    report.data["caller_role"] = {
        "gatewayRoleArn": role_arn,
        "roleCreatedAt": utc_text(created),
        "verifiedCallerRoleArn": control["verifiedCallerRoleArn"],
        "verifiedAt": verified_at,
        "allowedPrincipals": allowed,
    }


def _require_ready_target(ids: Identifiers, resolved: Resolved, report: Report) -> bool:
    target = resolved.target
    if not report.check("target.exists", target is not None, expected=f"网关上有目标 {ids.target_name}", actual=target is not None):
        return False
    assert target is not None
    report.equal("target.endpoint_matches", ids.runtime_endpoint, gateway.target_endpoint(target))
    return report.equal("target.ready", gateway.READY, target.get("status"))


def _open_session(deps: Deps, resolved: Resolved, report: Report) -> McpClient:
    client = deps.mcp(str(resolved.gateway["gatewayUrl"]))
    opened = client.initialize()
    report.data["initialize"] = opened
    report.check("mcp.initialize", opened["ok"], expected="HTTP 200 且有 result", actual=opened["http"])
    return client


def _service_tools(ids: Identifiers, client: McpClient, report: Report) -> list[dict[str, Any]]:
    """经网关 ``tools/list``，只看这个目标的工具；必须恰好是那七个（六个读数据的，加列出数据域的）。"""
    status, tools, _ = client.list_tools()
    prefix = ids.tool("")
    mine = [tool for tool in tools if str(tool.get("name") or "").startswith(prefix)]
    report.equal("tools.http", 200, status)
    report.equal("tools.exactly_seven", sorted(ids.tool_names), sorted(str(tool.get("name")) for tool in mine))
    report.data["tools"] = [
        {"name": tool.get("name"), "required": (tool.get("inputSchema") or {}).get("required")} for tool in mine
    ]
    report.data["gateway_tool_count"] = len(tools)
    return mine


def answered_refusal(result: CallResult) -> bool:
    """服务端作答了，答的是拒绝——两种形状都算：工具结果里 ``isError`` 为真（COA 自己的拒绝是这种），或者一个
    JSON-RPC 错误（拦截器的拒绝是这种：``-32002``，原因写在方括号里；平台或运行时把它压平成工具结果时是前一种）。"""
    return result.refused or (result.http == 200 and isinstance(result.payload.get("error"), dict))


def refusal_text(result: CallResult) -> str:
    """拒绝的文字：工具结果的文字，没有就是 JSON-RPC 错误的 ``message``。"""
    error = result.payload.get("error")
    return result.text or (str(error.get("message") or "") if isinstance(error, dict) else "")


def interceptor_reason(result: CallResult) -> str | None:
    """这次调用是被拦截器以“没有本人身份”拒绝的话，它说的原因词；不是就返回 ``None``。"""
    if not answered_refusal(result):
        return None
    match = _INTERCEPTOR_REFUSAL.search(refusal_text(result))
    return match.group(1) if match else None


def refused_by_interceptor(result: CallResult) -> bool:
    """直接经网关、不带主体令牌的一次调用被拦截器拒了，原因码对得上（``no_principal``）。"""
    return interceptor_reason(result) == INTERCEPTOR_NO_PRINCIPAL


def _admitted(result: CallResult) -> bool:
    """这次不带用户令牌的调用通过了启用开关和限额：专用服务先过这两关、计了数，然后才因为没有点名用户把它拒掉
    （没带令牌的调用读不到任何数据）。"""
    return result.refused and coa.NO_USER_CODE in result.text


def _head(result: CallResult) -> dict[str, Any]:
    return {"http": result.http, "isError": result.is_error, "head": result.body[:_HEAD]}


# ---- 试探调用：过不过开关、限额、“开放”这几关 ---------------------------------------------
#
# 切断开关、限额、开放的数据域这三步都靠同一种调用来判断：它过了专用服务的前几关没有。怎么发这个调用取决于网关：
#
# - 没挂拦截器：直接经网关、不带用户令牌。专用服务先过开关、数据域、限额（并计数），然后才因为没有点名用户把它
#   拒掉——所以“被拒且文字是 coa.identity.no_user”就是“过了前几关”，而且没有读任何数据。
# - 挂着拦截器：这样的调用被拦截器先拒，到不了 COA。于是以一个在数据域里有授权的测试账户登录控制台，由控制台
#   “试调一个工具”（后端把这个人的令牌封进主体令牌，拦截器解开写上，与 smoke-granted 同一条路）。专用服务的前几关
#   对谁的调用都一样（计数算在服务身份上），过了它们之后按这个人的授权读到数据——所以“成功”就是“过了前几关”。
#
# 被前几关拒掉时，两条路上都是专用服务自己的拒绝（工具结果 isError 加它的那句话），核对的文字不变。


@dataclass(frozen=True)
class Person:
    """以身份源里的一个测试账户登录控制台要用的几项（``smoke-granted`` 的那一组参数）。"""

    console_url: str
    ca_file: str
    workspace: str
    issuer: str
    login: str
    password_parameter: str
    call_timeout: float


PERSON_NEEDED = (
    "网关上挂着拦截器：不带本人令牌的调用被它先拒，到不了 COA，所以这一步要以一个在数据域里有授权的测试账户经控制台发调用。"
    "补上 --console-url、--console-ca-file、--console-workspace、--idp-issuer、--user-login、--user-password-parameter"
)


def _named(ids: Identifiers) -> dict[str, Any]:
    """读数据的调用带的参数：点名 ``--namespace-id``。

    1.0.11 起专用服务只按数据域 ID 读数据：不带的调用验过身份之后回一份可选的数据域清单，开放一个时也一样。
    1.0.10 在开放的多于一个时答“要点名数据域”，开放一个时替调用用那一个。所以一律点名。
    """
    return {"namespaceId": ids.namespace_id} if ids.namespace_id else {}


def _shown(arguments: dict[str, Any]) -> str:
    return json.dumps(arguments, ensure_ascii=False)


def _why_no_data(ids: Identifiers, login: str, text: str) -> str:
    """按本人读数据的那一次被拒时，专用服务的答话对应哪一种情形、操作者该做什么；认不出来是空串。"""
    domain = f"数据域 {ids.namespace_id}（--namespace-id，部署输入里的 LPCOA_NAMESPACE_ID）"
    if coa.NO_PIN_TEXT in text:
        return f"现在一个数据域都没有开放给 Agent。在控制台里打开{domain}的页面，把它开放给 Agent，再重跑这一步"
    if coa.NOT_PINNED_TEXT in text:
        return (
            f"{domain}没有开放给 Agent（或者这个 ID 不是一个数据域的 ID）。在控制台里打开它的页面，把它开放给 Agent；"
            "或者把部署输入里的 LPCOA_NAMESPACE_ID 改成一个已经开放、测试账户在上面有授权的数据域。然后重跑这一步"
        )
    if coa.NAMESPACE_REQUIRED_TEXT in text or coa.NAMESPACE_CHOICE_TEXT in text:
        return (
            "调用点名了数据域，专用服务却说没有点名：参数没有到专用服务（控制台的“试调一个工具”或网关没有把参数带过去）。"
            "这不是输入的问题，把这一步的结果文件交给维护的人"
        )
    if _identity_code("not_authorized") in text:
        return (
            f"测试账户 {login} 在{domain}上没有授权。由这个数据域的所有者（或平台管理员）在它的权限页上给这个账户授权；"
            "或者把部署输入里的 LPCOA_NAMESPACE_ID 改成这个账户有授权的那个已开放的数据域。然后重跑这一步"
        )
    return ""


@dataclass
class Answer:
    """一次试探调用的结果，两条路读成同一个形状。"""

    #: 专用服务作答了，答的是拒绝（文字在 ``text`` 里）
    refused: bool
    #: 过了开关、数据域和限额
    admitted: bool
    text: str
    #: 记进检查的 ``actual``
    shown: dict[str, Any]
    #: 记进结果的 ``calls``
    row: dict[str, Any]


class _Direct:
    """直接经网关、不带用户令牌（网关上没有拦截器时）。"""

    def __init__(self, client: McpClient, tool: str) -> None:
        self._client, self._tool = client, tool
        self.passes = f"不带用户令牌，随后被拒，文字包含 {coa.NO_USER_CODE!r}"
        self.past_the_pin = f"在下一关被拒，文字包含 {coa.NO_USER_CODE!r}"

    def call(self, label: str, arguments: dict[str, Any], *, again_if_cut: bool = False) -> Answer:
        result = self._client.call_tool(self._tool, arguments)
        return Answer(result.refused, _admitted(result), result.text, _head(result), result.row(label))

    def is_past_the_pin(self, answer: Answer) -> bool:
        return answer.refused and coa.NO_USER_CODE in answer.text


class _AsPerson:
    """以一个登录了控制台的测试账户“试调一个工具”（网关上挂着拦截器时）。"""

    def __init__(self, user: Any, tool: str, login: str, timeout: float, log: Callable[[str], None]) -> None:
        self._user, self._tool, self._timeout, self._log = user, tool, timeout, log
        self.passes = f"以 {login} 本人经控制台调用，成功（读到的是这个人的授权允许的数据）"
        self.past_the_pin = "被拒，但不是因为“没有开放”：这个账户在那个不存在的数据域里没有授权"

    def call(self, label: str, arguments: dict[str, Any], *, again_if_cut: bool = False) -> Answer:
        answer = self._user.call_tool(self._tool, arguments, timeout=self._timeout)
        attempt = 1
        if again_if_cut and answer["http"] != 200:
            # 安静一段时间之后的第一次调用可能很慢或被切断（接口文档 §4 第 11 步）：只在改任何东西之前的那一次重试
            self._log(f"{label} 没有拿到结果（HTTP {answer['http']}），重试一次")
            answer, attempt = self._user.call_tool(self._tool, arguments, timeout=self._timeout), 2
        text = str(answer["text"])
        shown = {"http": answer["http"], "isError": answer["isError"], "head": text[:_HEAD]}
        row = {"label": label, "tool": self._tool, "arguments": arguments, "via": "console", "attempt": attempt, **shown}
        return Answer(answer["http"] == 200 and answer["isError"] is True, answer["http"] == 200 and answer["isError"] is False, text, shown, row)

    def is_past_the_pin(self, answer: Answer) -> bool:
        return answer.refused and coa.NOT_PINNED_TEXT not in answer.text and coa.NO_PIN_TEXT not in answer.text


def _probe_path(resolved: Resolved, report: Report, person: Person | None) -> bool:
    """这一步的试探调用走哪条路：网关上挂着拦截器就是“以本人经控制台”，这时没给测试账户就拒绝运行（演练也是）。"""
    behind = behind_interceptor(resolved)
    report.data["behind_interceptor"] = behind
    if behind:
        if person is None:
            raise Refused(PERSON_NEEDED)
        check_base_url(person.console_url)
    return behind


def _plan_person(report: Report, person: Person) -> None:
    report.plan(f"{BEHIND_INTERCEPTOR}：下面的调用都以 {person.login} 本人经控制台发")
    report.plan(f"只读：取 SSM 参数 {person.password_parameter}（账号 {person.login} 的密码，不输出）")
    report.plan(f"以 {person.login} 经身份源 {person.issuer} 登录 {check_base_url(person.console_url)}（工作区 {person.workspace}）；每一次调用都是 POST …/api/tools/call")


def _open_probe(ids: Identifiers, deps: Deps, report: Report, resolved: Resolved, tool: str, person: Person | None) -> _Direct | _AsPerson | None:
    """执行模式：准备好发试探调用的那条路。准备不成（会话开不了、账户登不进去）是一项没过的检查，返回 ``None``——
    这时什么都还没有改。"""
    if not behind_interceptor(resolved):
        client = _open_session(deps, resolved, report)
        return _Direct(client, tool) if report.ok else None
    assert person is not None
    password = deps.ssm.get_parameter(Name=person.password_parameter, WithDecryption=True)["Parameter"]["Value"]
    user = deps.sso(check_base_url(person.console_url), person.ca_file, person.workspace)
    expected = f"{person.login} 经身份源登录进控制台"
    try:
        user.sign_in(person.login, password, person.issuer)
    except Exception as error:  # noqa: BLE001 - 登不进去是一项没过的检查，不是工具出错
        report.check("user.signed_in", False, expected=expected, actual=f"{type(error).__name__}: {error}"[:_HEAD])
        return None
    report.check("user.signed_in", True, expected=expected, actual=True)
    return _AsPerson(user, tool, person.login, person.call_timeout, deps.log)


# ---- precheck ----------------------------------------------------------------------------


def precheck(ids: Identifiers, deps: Deps, report: Report) -> None:
    """只读：网关、runtime、目标现在是什么样。任何模式下都不改东西。"""
    resolve(ids, deps, report)


# ---- 开放的数据域：写进控制项、核对、验证它确实管用 -----------------------------------------

PIN_HINT = "在控制台的数据域页面上把它开放给 Agent（运维命令：coa-wiring set-namespaces --execute）"


def _pin_state(ids: Identifiers, deps: Deps, report: Report, wanted: list[str] | None) -> list[str] | None:
    """读控制项里现在开放的数据域，核对能不能动它。不能动时返回 ``None``。

    ``wanted`` 是这次要写成（或要核对成）的那一组；``None`` 表示只是读，不打算改成什么。
    """
    assert ids.principal is not None
    control = coa.ControlTable(deps.dynamodb, ids.rate_table, ids.principal).control()
    wanted = list(control["namespaces"]) if wanted is None else wanted
    report.check(
        "pin.readable", not control["namespacesMalformed"],
        expected="控制项里的 namespaces 是一组数据域 ID，或者没有这一项", actual="不是字符串集合" if control["namespacesMalformed"] else "可读",
        detail="那一项被人手工改成了别的类型：runtime 此时拒绝一切调用。初始化函数不会覆盖它读不懂的值，要先在表里改回来或删掉这一项",
    )  # fmt: skip
    report.data["pin"] = {
        **(report.data.get("pin") or {}), "controlItem": control["namespaces"], "wanted": wanted,
        "setAt": control["namespacesSetAt"], "setBy": control["namespacesSetBy"],
    }  # fmt: skip
    return list(control["namespaces"]) if report.ok else None


def check_namespaces(ids: Identifiers, deps: Deps, report: Report) -> None:
    """只读：控制项里开放的数据域。

    给了 ``--namespace-id``：开放的恰好是它（运维命令换数据域之后的读回）。

    没给：控制项读得懂，报出现在开放的是哪些、最后一次是谁在何时改的。开放哪些数据域是在控制台的数据域页面上定的，
    所以这里不拿它和任何部署输入比：一个都没开放也是正常状态。
    """
    assert ids.principal is not None
    resolve(ids, deps, report, expect_pinned=False)
    if ids.namespace_id is None:
        _pin_state(ids, deps, report, None)
        return
    current = _pin_state(ids, deps, report, [ids.namespace_id])
    if current is None:
        return
    report.equal("pin.is_namespace_id", [ids.namespace_id], current, PIN_HINT)


def set_namespaces(ids: Identifiers, deps: Deps, report: Report, *, clear: bool) -> None:
    """把专用服务开放的数据域写成 ``--namespace-id`` 一个（``clear`` 为真是清空），然后读回。

    写入是有条件的：初始化函数只在控制项里的值还是本工具刚读到的那个时才写，所以两个人同时改不会互相覆盖。
    它不启用任何东西，也不代替授权：写进去的数据域，要它的所有者给调用所替的那个人授了权才读得到。
    已经是要写的值时什么也不做。清空之后专用服务拒绝一切调用，直到再次写入。
    """
    assert ids.principal is not None
    wanted = [] if clear else [str(ids.namespace_id)]
    resolve(ids, deps, report, expect_pinned=False)
    current = _pin_state(ids, deps, report, wanted)
    if current is None:
        return
    report.data["pin"]["before"] = current
    if current == wanted:
        report.check("pin.already_set", True, expected=wanted, actual=current, detail="控制项里已经是这个值，没有要改的")
        report.data["pin"]["changed"] = False
        return
    call = f"调用 {ids.initializer_function}：set-service-identity-namespaces，namespaces={wanted}，expected={current}"
    if not report.executing:
        report.plan(call + "（条件写入：届时控制项里已经不是这个值就不写）")
        report.plan(f"读回控制项，应当是 {wanted}")
        return
    deps.log(call)
    initializer = coa.Initializer(deps.lambda_, ids.initializer_function, ids.identity_name)
    response = initializer.set_namespaces(namespaces=wanted, expected=current, by=str(report.data.get("operator") or TOOL_AGENT))
    report.equal("set.namespaces", wanted, response.get("namespaces"))
    report.equal("set.previous", current, response.get("previous"))
    report.equal("set.principal", ids.principal, response.get("principal"))
    after = coa.ControlTable(deps.dynamodb, ids.rate_table, ids.principal).control()
    report.equal("pin.readback", wanted, after["namespaces"])
    report.data["pin"].update(after=after["namespaces"], changed=True, setAt=after["namespacesSetAt"], setBy=after["namespacesSetBy"])


def check_pin(ids: Identifiers, deps: Deps, report: Report, *, probe_tool: str, attempts: int, person: Person | None = None) -> None:
    """开放的数据域确实由控制项决定，而且它只是第二道锁。执行模式下临时改它，结束时恢复。

    三段，每段改完就调用，不重新部署：

    1. 清空 → 调用被拒，文字说这个服务不开放任何数据域；
    2. 改成一个**不存在的**数据域（本工具现生成的随机 ID，不由操作者给）→ 对原来那个的调用因为“没有开放”被拒；
       对这个 ID 的调用过了“开放”这一关，在下一关被拒（``coa.identity.no_user``）：控制项指过去，读不到数据；
    3. 恢复 → 调用重新过“开放”这一关，读回是原来的值。

    网关上没有拦截器时，这一步的调用都不带用户令牌，所以没有一次读到数据（专用服务只按一次调用所替的那个人读）：
    “过了开放这一关”看的是它随后因没有点名用户被拒，而不是因没有开放被拒。数据域之后的那道锁——这个人自己在那里的
    授权——由 ``smoke-user-token --user-granted no`` 和 ``smoke-granted`` 验，不在这一步。

    网关上挂着拦截器时（``person``），调用以一个在原来那个数据域里有授权的测试账户经控制台发（见上面“试探调用”）：
    基线和恢复之后读到数据；清空、指向别处时的两种拒绝是专用服务同样的两句话；对那个不存在的 ID 的调用过了“开放”
    这一关，因为这个账户在那里没有授权被拒——同样读不到任何东西。

    第二段为什么不用一个真实的数据域：控制项指着谁，带用户令牌的调用就按那个用户**本人**在那里的授权判定。
    指向一个真实的、没打算开放的数据域，平台管理员和在那里有授权的人在这段时间里经这个网关读到的就是它，
    而且网关的调用不带命名空间，是不声不响地换了数据域。指向一个不存在的 ID，任何人都读不到任何东西。

    执行模式会让所有经这个网关调 COA 的调用短暂失败，必须独占地跑。不管中途出什么事都会尝试恢复；恢复不了就退到
    清空——什么都不开放，对所有人都读不到数据——结果里 ``restore.namespaces`` 不过。连清空也做不到时，
    ``restore.cleared_instead`` 也不过，并写明控制项里现在是什么、补哪一条命令。

    恢复只撤销本工具自己的改动：控制项里还是这次运行写进去的值时才写回原值。运行期间被别人改过（比如有人有意
    清空了它），就不动它，``restore.pin_untouched_by_others`` 不过，并写明现在是什么、是谁在什么时候改的。
    """
    assert ids.principal is not None and ids.namespace_id is not None
    original = [ids.namespace_id]
    resolved = resolve(ids, deps, report)
    _require_ready_target(ids, resolved, report)
    table = coa.ControlTable(deps.dynamodb, ids.rate_table, ids.principal)
    before = table.control()
    report.equal("control.enabled_before", True, before["enabled"])
    report.equal("pin.before", original, before["namespaces"], PIN_HINT)
    if not report.ok:
        return
    tool = ids.tool(probe_tool)
    behind = _probe_path(resolved, report, person)
    if not report.executing:
        if behind:
            assert person is not None
            _plan_person(report, person)
            passes, past = "成功", "被拒，但不是因为“没有开放”（这个账户在那里没有授权）"
        else:
            passes = f"不带用户令牌，随后被拒，文字包含 {coa.NO_USER_CODE!r}"
            past = f"因没有点名用户被拒，文字包含 {coa.NO_USER_CODE!r}"
        report.plan(f"tools/call {tool} {{}}：基线，应当过“开放”这一关（{passes}）")
        report.plan(f"调用 {ids.initializer_function}：set-service-identity-namespaces 清空；调用应当被拒，文字包含 {coa.NO_PIN_TEXT!r}")
        report.plan(
            f"再改成一个不存在的数据域（届时现生成的随机 ID）：对 {ids.namespace_id} 的调用应当被拒，文字包含 {coa.NOT_PINNED_TEXT!r}；"
            f"对那个 ID 的调用应当过了“开放”这一关、{past}"
        )
        report.plan(f"恢复成 {original}；再调一次应当重新过“开放”这一关；读回是 {original}。恢复不了就清空")
        return
    # 不存在的数据域：随机 UUID，由本工具生成。不接受操作者给的 ID——给得出来的都是真实的数据域。
    nowhere = deps.new_namespace_id()
    while nowhere == ids.namespace_id:  # pragma: no cover - 随机 UUID 撞上的可能可以忽略，但撞上了后果不能忽略
        nowhere = deps.new_namespace_id()
    if not guard.is_uuid(nowhere):
        raise Refused("生成的命名空间 ID 不是 UUID")
    report.data["pin"]["probeNamespace"] = nowhere
    initializer = coa.Initializer(deps.lambda_, ids.initializer_function, ids.identity_name)
    by = str(report.data.get("operator") or TOOL_AGENT)
    probe = _open_probe(ids, deps, report, resolved, tool, person)
    if probe is None:
        return
    rows: list[dict[str, Any]] = []
    report.data["calls"] = rows

    def call(label: str, arguments: dict[str, Any], *, again_if_cut: bool = False) -> Answer:
        result = probe.call(label, arguments, again_if_cut=again_if_cut)
        rows.append(result.row)
        return result

    # 基线和恢复之后点名原来那个数据域：1.0.11 起没带数据域 ID 的调用什么都不读，只回一份清单。
    baseline = call("baseline", _named(ids), again_if_cut=True)
    report.check("baseline.succeeded", baseline.admitted, expected=f"改之前调用过了“开放”这一关（{probe.passes}）", actual=baseline.shown)
    if not report.ok:
        return

    # 这次运行写进控制项的值，按先后：（数据域，函数应答里的时间）。恢复时凭它认出“现在的值是不是我写的”。
    wrote: list[tuple[list[str], int | None]] = []
    current = original
    try:
        _write_pin(initializer, wrote, [], expected=current, by=by)
        current = []
        changed_at = deps.monotonic()
        first_refusal: float | None = None
        for attempt in range(1, attempts + 1):
            result = call(f"cleared {attempt}", {})
            refused = result.refused and coa.NO_PIN_TEXT in result.text
            if attempt == 1:
                report.check(
                    "cleared.next_call_refused", refused,
                    expected=f"清空后的第一次调用被拒，文字包含 {coa.NO_PIN_TEXT!r}", actual=result.shown,
                )
            if refused:
                first_refusal = round(deps.monotonic() - changed_at, 1)
                break
        report.data["seconds_from_clear_to_first_refusal"] = first_refusal
        result = call("cleared, named", {"namespaceId": ids.namespace_id})
        report.check(
            "cleared.named_namespace_refused", result.refused and coa.NO_PIN_TEXT in result.text,
            expected="清空后点名原来的数据域同样被拒：没有默认数据域", actual=result.shown,
        )
        state = table.control()
        report.equal("cleared.readback", [], state["namespaces"])

        # 第二段之前再认一次：控制项里的“空”还是本工具刚才那次清空吗？以“现在是空”为条件去写，分不清
        # 这个空是自己的还是别人此刻有意清的——是别人的，第二段和之后的写回就会把他的清空盖掉。不是自己的就到此为止，
        # 恢复那一步会如实报、不动它。
        if _written_by_this_run(state, wrote, by):
            _write_pin(initializer, wrote, [nowhere], expected=current, by=by)
            current = [nowhere]
            result = call("moved, original", {"namespaceId": ids.namespace_id})
            report.check(
                "moved.original_namespace_refused", result.refused and coa.NOT_PINNED_TEXT in result.text,
                expected=f"控制项指向别处之后，对原来那个数据域的调用被拒，文字包含 {coa.NOT_PINNED_TEXT!r}", actual=result.shown,
            )
            result = call("moved, nowhere", {"namespaceId": nowhere})
            report.check(
                "moved.pinned_namespace_needs_a_grant", probe.is_past_the_pin(result),
                expected=f"对控制项指着的那个 ID 的调用过了“开放”这一关，{probe.past_the_pin}：控制项指过去读不到数据",
                actual=result.shown,
            )
            report.check(
                "moved.no_internal_ids", ids.principal not in result.text and nowhere not in result.text,
                expected="拒绝的文字里没有主体和命名空间的标识", actual=result.shown,
            )
    finally:
        _restore_pin(ids, initializer, table, report, original=original, by=by, wrote=wrote, nowhere=nowhere)
    result = call("restored 1", _named(ids))
    for attempt in range(2, attempts + 1):
        if result.admitted:
            break
        deps.sleep(5)
        result = call(f"restored {attempt}", _named(ids))
    report.check("restored.call_succeeds", result.admitted, expected=f"恢复后的调用重新过了“开放”这一关（{probe.passes}）", actual=result.shown)
    after = _read_pin(table)
    report.equal("restored.readback", original, "读不到控制项" if after is None else after)


def _read_pin(table: coa.ControlTable) -> list[str] | None:
    """控制项里现在开放的数据域；读不到表时是 ``None``（恢复途中不能因为读不到就停下）。"""
    try:
        return list(table.control()["namespaces"])
    except Exception:  # noqa: BLE001 - 读不到就是“不知道现在是什么”，由调用方如实报
        return None


def _write_pin(
    initializer: coa.Initializer, wrote: list[tuple[list[str], int | None]], namespaces: list[str], *, expected: list[str], by: str
) -> None:
    """让初始化函数把数据域写成 ``namespaces``，并在 ``wrote`` 里记下这次写入。

    先记后写：没拿到应答的写入可能已经生效，所以它也算“可能是我写的”（时间记为 ``None``）。
    函数明说没写（条件不成立、参数被拒）的，不算。
    """
    wrote.append((namespaces, None))
    try:
        response = initializer.set_namespaces(namespaces=namespaces, expected=expected, by=by)
    except coa.CoaError as error:
        if not error.uncertain:
            wrote.pop()
        raise
    at = response.get("at")
    wrote[-1] = (namespaces, at if isinstance(at, int) and not isinstance(at, bool) else None)


def _written_by_this_run(state: dict[str, Any], wrote: list[tuple[list[str], int | None]], by: str) -> bool:
    """控制项里现在的数据域是不是这次运行写进去的。

    是：数据域等于这次运行某一次写的值，“谁改的”是本工具报的那个操作者，“何时改的”等于函数应答里的时间
    （那次写入没拿到应答、不知道时间时，只比前两项）。从最后一次写入往前比；一次确实生效过的写入没对上，
    更早写的值就不可能还在——再对上也是别人写的。
    """
    for namespaces, at in reversed(wrote):
        same_value = state["namespaces"] == namespaces and state["namespacesSetBy"] == by
        if same_value and (at is None or state["namespacesSetAt"] == at):
            return True
        if at is not None:
            return False
    return False


def _restore_pin(  # noqa: PLR0913 - 恢复要知道原值、这次运行写过什么、第二段用的那个 ID
    ids: Identifiers,
    initializer: coa.Initializer,
    table: coa.ControlTable,
    report: Report,
    *,
    original: list[str],
    by: str,
    wrote: list[tuple[list[str], int | None]],
    nowhere: str,
) -> None:
    """撤销这次运行对开放的数据域做的改动：写回 ``original``；写不回就清空；清空也不成就说清楚现在是什么、补哪一条命令。

    只撤销自己的改动。每一步先读表里的现值（之前任何一次写入都可能“没拿到应答但已经生效”），再看它是不是这次运行
    写的（``_written_by_this_run``）：是，才以它为条件写；不是——运行期间有人改过它，比如有意清空——就不动，如实报。
    读一次再以读到的值为条件去写，本身防不了“盖掉别人的修改”：条件只保证读和写之间没有人动，保证不了读到的值是自己的。
    清空是对所有人都读不到数据的状态；停在别的任何值上都不算。
    """
    back = f"coa-wiring set-namespaces … --principal {ids.principal} --namespace-id {original[0]} --execute"
    clear = f"coa-wiring set-namespaces … --principal {ids.principal} --clear --execute"

    def read() -> dict[str, Any] | None:
        try:
            return table.control()
        except Exception:  # noqa: BLE001 - 恢复途中读不到表：按“不知道现在是什么”往下做，最后如实报
            return None

    def write(namespaces: list[str], expected: list[str]) -> str:
        try:
            _write_pin(initializer, wrote, namespaces, expected=expected, by=by)
        except coa.CoaError as error:
            return str(error)
        return ""

    def changed_by_others(state: dict[str, Any], problems: list[str]) -> None:
        actual = state["namespaces"]
        when = state["namespacesSetAt"]
        stamp = utc_text(datetime.datetime.fromtimestamp(when, datetime.UTC)) if when is not None else "没有记录"
        report.check(
            "restore.pin_untouched_by_others", False,
            expected="运行期间控制项里的数据域只被本工具改过",
            actual={"namespaces": actual, "setBy": state["namespacesSetBy"], "setAt": stamp},
            detail=(
                f"这次运行期间控制项被别人改过：现在开放的数据域是 {actual}（表里记的最后一次修改：{state['namespacesSetBy'] or '没有记录'}，{stamp}），"
                "不是本工具写进去的值。本工具没有动它——写回原值会盖掉别人有意做的修改（比如清空）。"
                f"要不要写回由你和改它的人定；写回的命令：{back}"
            ),
        )  # fmt: skip
        report.check(
            "restore.namespaces", False, expected=original, actual=f"{actual}（{'；'.join(problems)}）" if problems else actual,
            detail="没有写回原来的数据域：控制项被别人改过，见 restore.pin_untouched_by_others",
        )  # fmt: skip

    problems: list[str] = []
    state = read()
    if state is not None and state["namespaces"] != original:
        if not _written_by_this_run(state, wrote, by):
            changed_by_others(state, problems)
            return
        problem = write(original, state["namespaces"])
        if problem:
            problems.append(f"写回原值：{problem}")
        state = read()
    if state is not None and state["namespaces"] == original:
        report.check("restore.namespaces", True, expected=original, actual=state["namespaces"])
        return
    # 写不回原值：退到清空——仍然只在现值是这次运行写的时候。读不到现值时条件写入用不上，就不写，如实报。
    if state is not None and state["namespaces"]:
        if not _written_by_this_run(state, wrote, by):
            changed_by_others(state, problems)
            return
        problem = write([], state["namespaces"])
        if problem:
            problems.append(f"清空：{problem}")
        state = read()
    actual = None if state is None else state["namespaces"]
    shown = "读不到控制项" if actual is None else actual
    report.check(
        "restore.namespaces", False, expected=original, actual=f"{shown}（{'；'.join(problems)}）" if problems else shown,
        detail=(
            f"没能写回原来的数据域。排除原因后补这一条：{back}"
            + ("" if actual != [] else "。现在控制项里没有开放任何数据域：专用服务拒绝一切调用，谁也读不到数据")
        ),
    )  # fmt: skip
    if actual != []:
        if actual == [nowhere]:
            what = "它是本工具现生成的、不存在的数据域，读不到数据，但专用服务没有回到原来的数据域。"
        elif actual is None:
            what = ""
        else:
            what = "它不是本工具这次生成的那个 ID：先弄清它是哪个数据域、是谁写的，带用户令牌的调用此刻按本人在那里的授权读它。"
        report.check(
            "restore.cleared_instead", False, expected="写不回原值时退到清空（[]）：对所有人都不开放", actual=shown,
            detail=(
                f"也没能清空。控制项里的数据域现在是：{shown}。{what}"
                f"先补这一条把它清空：{clear}；再补这一条写回：{back}。要立刻停掉专用服务用 disable-service-identity"
            ),
        )  # fmt: skip


# ---- 目标：建、等就绪、重新同步、删 ------------------------------------------------------


def create_target(ids: Identifiers, deps: Deps, report: Report, *, timeout: float, interval: float) -> None:
    """在指定网关上建目标并等到 READY。同名目标已存在且指向同一个 runtime 时只等就绪，不重建。"""
    resolved = resolve(ids, deps, report)
    existing = resolved.target
    if existing is not None:
        report.equal(
            "target.endpoint_matches",
            ids.runtime_endpoint,
            gateway.target_endpoint(existing),
            "同名目标已经存在；它指向别的地址时本工具不改它",
        )
    if not report.ok:
        return
    request = gateway.target_request(ids, resolved.gateway_id)
    if not report.executing:
        if existing is None:
            report.plan(f"create_gateway_target：在 {resolved.gateway_id} 上建目标 {ids.target_name} → {ids.runtime_endpoint}")
        report.plan(f"轮询 get_gateway_target，直到状态是 READY 或超过 {timeout:g} 秒")
        return
    if existing is None:
        created = deps.control.create_gateway_target(**request)
        target_id = created["targetId"]
        deps.log(f"目标已创建：{target_id} {created.get('status')}")
    else:
        target_id = existing["targetId"]
    report.data["created"] = existing is None
    target, waited = gateway.wait_target(
        deps.control, resolved.gateway_id, target_id,
        monotonic=deps.monotonic, sleep=deps.sleep, timeout=timeout, interval=interval,
    )
    report.data["target"] = gateway.target_summary(target)
    report.data["waited_seconds"] = waited
    report.equal("target.ready", gateway.READY, target.get("status"), str(target.get("statusReasons") or ""))


def sync_target(ids: Identifiers, deps: Deps, report: Report, *, timeout: float, interval: float) -> None:
    """让网关重新读一遍目标的工具清单。COA 发布改了工具的定义之后要做。"""
    resolved = resolve(ids, deps, report)
    target = resolved.target
    report.check("target.exists", target is not None, expected=f"网关上有目标 {ids.target_name}", actual=target is not None)
    if not report.ok or target is None:
        return
    if not report.executing:
        report.plan(f"synchronize_gateway_targets：{resolved.gateway_id} 的目标 {target['targetId']}")
        report.plan(f"轮询 get_gateway_target，直到状态是 READY 或超过 {timeout:g} 秒")
        return
    before = gateway.target_summary(target)["lastSynchronizedAt"]
    deps.control.synchronize_gateway_targets(gatewayIdentifier=resolved.gateway_id, targetIdList=[target["targetId"]])
    after, waited = gateway.wait_target(
        deps.control, resolved.gateway_id, target["targetId"],
        monotonic=deps.monotonic, sleep=deps.sleep, timeout=timeout, interval=interval,
    )
    summary = gateway.target_summary(after)
    report.data["target"] = summary
    report.data["waited_seconds"] = waited
    report.equal("target.ready", gateway.READY, after.get("status"), str(after.get("statusReasons") or ""))
    report.check(
        "target.resynchronized",
        summary["lastSynchronizedAt"] is not None and summary["lastSynchronizedAt"] != before,
        expected=f"同步时间不同于同步前的 {before}",
        actual=summary["lastSynchronizedAt"],
    )


def delete_target(
    ids: Identifiers, deps: Deps, report: Report, *, confirm_target_id: str, timeout: float, interval: float
) -> None:
    """删掉指定网关上的目标（建错了要重来时用）。必须把要删的目标 ID 再报一遍。"""
    resolved = resolve(ids, deps, report)
    target = resolved.target
    report.check("target.exists", target is not None, expected=f"网关上有目标 {ids.target_name}", actual=target is not None)
    if target is not None:
        report.equal("target.confirmed", target["targetId"], confirm_target_id, "--confirm-target-id 必须等于查到的目标 ID")
    if not report.ok or target is None:
        return
    if not report.executing:
        report.plan(f"delete_gateway_target：{resolved.gateway_id} 的目标 {target['targetId']}（{ids.target_name}）")
        return
    deps.control.delete_gateway_target(gatewayIdentifier=resolved.gateway_id, targetId=target["targetId"])
    gone, waited = gateway.wait_target_gone(
        deps.control, resolved.gateway_id, target["targetId"],
        monotonic=deps.monotonic, sleep=deps.sleep, timeout=timeout, interval=interval,
    )
    report.data["waited_seconds"] = waited
    report.check("target.deleted", gone, expected="目标不在网关的目标清单里", actual=gone)


# ---- 授权前冒烟 --------------------------------------------------------------------------


def smoke_ungranted(
    ids: Identifiers, deps: Deps, report: Report, *, probe_tool: str, coa_checks: bool, audit_wait: float
) -> None:
    """不带用户令牌的调用：七个工具列得出来，工具调用必须因为“没有点名用户”被拒。

    专用服务只按一次调用所替的那个人读数据，没有服务身份后备。这次拒绝发生在启用开关和限额之后，
    所以它说明开关已开、计数可写，而没有任何数据可读。任何时候都可以做：数据域里给谁授了权都不影响它。
    """
    resolved = resolve(ids, deps, report)
    _require_ready_target(ids, resolved, report)
    if not report.ok:
        return
    if not report.executing:
        report.plan("经网关 initialize、tools/list：应当恰好七个工具")
        if behind_interceptor(resolved):
            report.plan(f"{BEHIND_INTERCEPTOR}。tools/call {ids.tool(probe_tool)} {_shown(_named(ids))}：应当{INTERCEPTOR_EXPECTED}；COA 一侧的两项不核对")
            return
        report.plan(f"tools/call {ids.tool(probe_tool)} {_shown(_named(ids))}：应当被拒，文字包含 {coa.NO_USER_CODE!r}，不含主体和命名空间的标识")
        if coa_checks:
            report.plan(
                f"只读：计数表 {ids.rate_table} 的日计数应当加一；日志组 {ids.runtime_log_group} 里应当有"
                f" refused/{coa.NO_USER_AUDIT_REASON} 的审计行，行里是这个主体和这个命名空间"
            )
        return
    assert ids.principal is not None and ids.namespace_id is not None
    table = coa.ControlTable(deps.dynamodb, ids.rate_table, ids.principal)
    client = _open_session(deps, resolved, report)
    _service_tools(ids, client, report)
    if not report.ok:
        return
    started = deps.now()
    before = table.day_calls(started) if coa_checks else 0
    result = client.call_tool(ids.tool(probe_tool), _named(ids))
    report.data["calls"] = [result.row("ungranted")]
    report.equal("ungranted.http", 200, result.http)
    behind = behind_interceptor(resolved)
    report.data["behind_interceptor"] = behind
    if behind:
        report.check("ungranted.refused", answered_refusal(result), expected="被拒：JSON-RPC 错误，或 isError 为真", actual=_head(result))
        report.check(
            "ungranted.refused_by_interceptor", refused_by_interceptor(result),
            expected=INTERCEPTOR_EXPECTED, actual=result.body[:_HEAD], detail=BEHIND_INTERCEPTOR,
        )
    else:
        report.check("ungranted.refused", result.refused, expected="isError 为真", actual=_head(result))
        report.check("ungranted.no_user_code", coa.NO_USER_CODE in result.text, expected=f"包含 {coa.NO_USER_CODE!r}", actual=result.body[:_HEAD])
    # 拒绝的文字会给到调用方的模型和用户：主体和命名空间是谁，只在 COA 的审计行里（下面 --coa-checks 核对）。
    said = refusal_text(result)
    report.check(
        "ungranted.no_internal_ids", ids.principal not in said and ids.namespace_id not in said,
        expected="文字里没有主体的 sub，也没有命名空间 ID", actual=result.body[:_HEAD],
    )
    if behind or not coa_checks:
        why = BEHIND_INTERCEPTOR if behind else "没有给 --coa-checks"
        report.skip("coa.call_counted", why)
        report.skip("coa.audit_refused_no_user", why)
        return
    finished = deps.now()
    if finished.astimezone(datetime.UTC).date() != started.astimezone(datetime.UTC).date():
        report.skip("coa.call_counted", "调用跨了 UTC 零点，日计数换了一项")
    else:
        after = table.day_calls(finished)
        report.check(
            "coa.call_counted", after >= before + 1, expected=f"日计数 >= {before + 1}", actual=after,
            detail="没带用户令牌的调用先通过开关并计数，然后才因为没有点名用户被拒",
        )
    # 行里要有这个主体和这个命名空间：拒绝的是谁、在哪，现在只有这里看得到。
    tokens = [probe_tool, "refused", coa.NO_USER_AUDIT_REASON, ids.principal, ids.namespace_id]
    since = started - datetime.timedelta(seconds=5)
    waited_from = deps.monotonic()
    while True:
        lines = coa.audit_lines(deps.logs, ids.runtime_log_group, since, tokens)
        if lines or deps.monotonic() - waited_from >= audit_wait:
            break
        deps.sleep(5)
    report.check(
        "coa.audit_refused_no_user", bool(lines), expected="至少一行含 " + "、".join(tokens) + " 的审计行",
        actual=len(lines), detail=f"日志组 {ids.runtime_log_group}，等了至多 {audit_wait:g} 秒",
    )


# ---- 通道冒烟：部署时做，不需要任何数据域 --------------------------------------------------


def smoke_channel(ids: Identifiers, deps: Deps, report: Report, *, probe_tool: str) -> None:
    """通道接通了，而且读不到任何数据：部署时接完线就做，不需要数据域，也不需要任何人的令牌。

    经网关调一次“列出数据域”，不带用户令牌，必须被拒。被拒的原因取决于控制项里现在开放了什么：

    - 一个都没开放（刚部署完就是这样）：拒绝的文字是“没有数据域开放给 Agent”。它来自专用服务读控制项的
      那一步，所以同时说明网关 → 目标 → 专用服务 → 控制项这一路是通的；
    - 已经有开放的（数据域是在控制台里开放的，之后重跑这一步）：拒绝的原因是“没有点名用户”。

    两种都不改任何东西，也不读任何数据。开放哪个数据域在控制台的数据域页面上做，不在这里。

    网关上已经挂着拦截器时（升级命令先挂拦截器、后到最后一个关口；或者以后重跑这一步），没带主体令牌的调用被
    拦截器先拒，到不了 COA：这时核对的是拦截器的拒绝（``INTERCEPTOR_NO_PERSON``），COA 一侧的那两种原因记为
    跳过并写明为什么；七个工具和控制项的只读核对照做。``lpcoa-deploy up`` 第一次运行时这一步排在挂接之前，
    所以从零部署的环境上 COA 一侧的原因是真的核对过的。
    """
    resolved = resolve(ids, deps, report)
    _require_ready_target(ids, resolved, report)
    if not report.ok:
        return
    if not report.executing:
        report.plan("经网关 initialize、tools/list：应当恰好七个工具")
        report.plan(f"只读：控制项（计数表 {ids.rate_table}）里现在开放了哪些数据域")
        if behind_interceptor(resolved):
            report.plan(
                f"{BEHIND_INTERCEPTOR}。tools/call {ids.tool(probe_tool)} {{}}（不带用户令牌）：应当{INTERCEPTOR_EXPECTED}；"
                "COA 一侧的拒绝原因不核对"
            )
            return
        report.plan(
            f"tools/call {ids.tool(probe_tool)} {{}}（不带用户令牌）：应当被拒——一个都没开放时文字包含 {coa.NO_PIN_TEXT!r}，"
            f"已有开放的时包含 {coa.NO_USER_CODE!r}"
        )
        return
    assert ids.principal is not None
    control = coa.ControlTable(deps.dynamodb, ids.rate_table, ids.principal).control()
    report.check("control.readable", not control["namespacesMalformed"], expected="控制项里的数据域读得懂", actual=not control["namespacesMalformed"])
    report.check("control.enabled", control["enabled"], expected="服务身份已启用", actual=control["enabled"])
    report.data["open"] = {"namespaces": control["namespaces"], "setBy": control["namespacesSetBy"], "setAt": control["namespacesSetAt"]}
    client = _open_session(deps, resolved, report)
    _service_tools(ids, client, report)
    if not report.ok:
        return
    result = client.call_tool(ids.tool(probe_tool), {})
    report.data["calls"] = [result.row("channel")]
    report.equal("channel.http", 200, result.http)
    behind = behind_interceptor(resolved)
    report.data["behind_interceptor"] = behind
    report.check(
        "channel.refused", answered_refusal(result) if behind else result.refused,
        expected=("被拒（JSON-RPC 错误，或 isError 为真）" if behind else "isError 为真") + "：没有用户令牌的调用读不到任何东西", actual=_head(result),
    )
    if behind:
        report.check(
            "channel.refused_by_interceptor", refused_by_interceptor(result),
            expected=INTERCEPTOR_EXPECTED, actual=result.body[:_HEAD], detail=BEHIND_INTERCEPTOR,
        )
        # 调用到不了 COA：它为什么拒（没有数据域开放 / 没有点名用户）这一次看不到
        report.skip("channel.nothing_open", BEHIND_INTERCEPTOR)
        report.skip("channel.refused_for_naming_no_user", BEHIND_INTERCEPTOR)
    elif control["namespaces"]:
        report.check(
            "channel.refused_for_naming_no_user", coa.NO_USER_CODE in result.text,
            expected=f"已有数据域开放：拒绝的文字包含 {coa.NO_USER_CODE!r}", actual=result.body[:_HEAD],
        )
    else:
        report.check(
            "channel.nothing_open", coa.NO_PIN_TEXT in result.text,
            expected=f"一个都没开放：拒绝的文字包含 {coa.NO_PIN_TEXT!r}", actual=result.body[:_HEAD],
            detail="文字不对时：专用服务没有读到控制项（没启用、资源策略没验证），或者它不是读控制项的版本",
        )
    said = refusal_text(result)
    report.check(
        "channel.no_internal_ids", ids.principal not in said and not any(entry in said for entry in control["namespaces"]),
        expected="文字里没有主体的 sub，也没有任何数据域的 ID", actual=result.body[:_HEAD],
    )


# ---- 带用户令牌的一组：没带、无效、有效 --------------------------------------------------

#: 伪造令牌里写的用户：一个不存在的 sub。
FORGED_SUBJECT = "00000000-0000-4000-8000-000000000000"
HUB_AGENT = "hub"  # 控制台“试调一个工具”自报的 agentId


def forged_token(now: datetime.datetime) -> str:
    """一枚样子齐全、但不是身份源签的令牌：声明都照接口文档写，签名是一串固定的字节。

    COA 必须因为验签不过而拒绝它（``coa.identity.token_invalid``）；它被接受是缺陷。
    """

    def part(document: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(document).encode()).rstrip(b"=").decode()

    issued = int(now.timestamp())
    claims = {
        "iss": "https://coa-wiring.invalid/realms/none",
        "aud": "coa-mcp-delegated",
        "azp": "launchpad-web",
        "sub": FORGED_SUBJECT,
        "email": "forged@coa-wiring.invalid",
        "iat": issued,
        "exp": issued + 900,
    }
    signature = base64.urlsafe_b64encode(b"coa-wiring: not a signature " * 9).rstrip(b"=").decode()
    return f"{part({'alg': 'RS256', 'typ': 'JWT', 'kid': 'coa-wiring-smoke'})}.{part(claims)}.{signature}"


def _identity_code(code: str) -> str:
    return f"{coa.IDENTITY_CODE_PREFIX}{code}"


def smoke_user_token(
    ids: Identifiers, deps: Deps, report: Report, *,
    probe_tool: str, user_granted: bool,
    console_url: str, ca_file: str, workspace: str, issuer: str, login: str, password_parameter: str,
    coa_checks: bool, audit_wait: float, call_timeout: float, require_interceptor: bool = False,
) -> None:
    """最终用户身份（``coa/docs/cn/interfaces/mcp-service-identity.md`` §3a）在这套环境上的三种情形，各发真实的调用。

    ``require_interceptor``（挂接之后的那一次用）：网关上必须挂着拦截器，否则这一步不通过。挂着时，直接经网关的
    四次由它先拒——调用方自己写的令牌它不认；经控制台的那一次能读到数据，只可能是后端把这个人的令牌封进主体令牌、
    拦截器解开写上的（后端在挂着拦截器的网关上不自己带明文，带了也被丢掉）。所以三件事一起成立就是走了密封路：
    网关上有拦截器、直连的四次拿到的是它的拒绝、经控制台的一次按这个人读到了数据。

    - **没带令牌**：直接经网关调两次，一次只带调用方引用，一次再自报“没有用户的原因”是 ``system_task``。两次都
      必须被拒并说明没有点名用户（``coa.identity.no_user``）：专用服务没有服务身份后备，服务主体在
      数据域里有没有授权都一样，自报的原因换不来放行。
    - **无效令牌**：直接经网关调，``_meta`` 里放一枚伪造的令牌、一个空串。两次都必须被拒，原因分别是验签不过和
      不是令牌。
    - **有效令牌**：以身份源里的一个账号登录控制台，由控制台“试调一个工具”。控制台的后端给调用带上这个用户的令牌，
      经网关、拦截器到 COA：用户有授权就成功，没有就被拒（``coa.identity.not_authorized``），由 ``user_granted`` 说。

    ``coa_checks``：只读核对 COA 的审计行——没带的两次是 ``refused`` / ``user_token_missing``，有效的那次是
    ``identity: user`` 且调用方是 ``hub``，两次无效各有自己的原因。有效那次如果被拒、原因是 ``user_token_missing``，
    说明令牌没有到 COA（拦截器删了，或者控制台没有带）。
    """
    base = check_base_url(console_url)
    resolved = resolve(ids, deps, report)
    _require_ready_target(ids, resolved, report)
    if not report.ok:
        return
    tool = ids.tool(probe_tool)
    named = _named(ids)
    none_expected = f"被拒，文字包含 {_identity_code('no_user')}"
    valid_expected = "成功" if user_granted else f"被拒，文字包含 {_identity_code('not_authorized')}"
    if not report.executing:
        report.plan(
            f"经网关 initialize；tools/call {tool} {_shown(named)}，_meta 里只有调用方引用（没带令牌）：应当{none_expected}；"
            f"再自报 noUserReason=system_task：同样应当{none_expected}"
        )
        report.plan(
            f"tools/call {tool} {_shown(named)}，_meta 里带一枚伪造的令牌：应当被拒，文字包含 {_identity_code('token_invalid')}；"
            f"再带一个空串：应当被拒，文字包含 {_identity_code('token_malformed')}"
        )
        report.plan(f"只读：取 SSM 参数 {password_parameter}（账号 {login} 的密码，不输出）")
        report.plan(f"以 {login} 经身份源 {issuer} 登录 {base}（工作区 {workspace}）")
        report.plan(f"POST {base}/api/tools/call {{name: {tool}, arguments: {_shown(named)}}}（控制台给它带上这个用户的令牌）：应当{valid_expected}")
        if coa_checks:
            report.plan(
                f"只读：日志组 {ids.runtime_log_group} 里应当有五行审计行：refused/{coa.NO_USER_AUDIT_REASON} 两行、"
                "user_token_invalid 和 user_token_malformed 各一行、identity=user 且 caller_agent_id=hub 的一行"
            )
        return
    client = _open_session(deps, resolved, report)
    if not report.ok:
        return
    started = deps.now()
    marker = "coa-wiring-" + started.astimezone(datetime.UTC).strftime("%Y%m%dT%H%M%SZ")
    rows: list[dict[str, Any]] = []

    behind = behind_interceptor(resolved)
    report.data["behind_interceptor"] = behind
    if require_interceptor:
        report.check(
            "gateway.interceptor_attached", behind, expected="网关上挂着拦截器（interceptorConfigurations 非空）", actual=behind,
            detail="这一次要确认的是密封路；网关上没有拦截器时，读到数据不经过密封路，不能算",
        )

    def expect(label: str, http: int, is_error: bool | None, text: str, *, succeeds: bool, code: str | None, why: str = "") -> None:
        shown = {"http": http, "isError": is_error, "head": text[:_HEAD]}
        report.equal(f"{label}.http", 200, http)
        if succeeds:
            report.check(f"{label}.succeeded", http == 200 and is_error is False, expected="isError 为假", actual=shown, detail=why)
            # 不是错误、却一行数据也没读：专用服务回的是可选的数据域清单，点名的数据域没有到它那里
            report.check(
                f"{label}.read_named_domain", coa.NAMESPACE_CHOICE_TEXT not in text,
                expected="读的是点名的数据域，不是一份可选的数据域清单", actual=text[:_HEAD],
                detail=_why_no_data(ids, login, text),
            )
            return
        report.check(f"{label}.refused", http == 200 and is_error is True, expected="isError 为真", actual=shown, detail=why)
        assert code is not None
        report.check(f"{label}.code", _identity_code(code) in text, expected=f"包含 {_identity_code(code)}", actual=text[:_HEAD])

    def expect_direct(label: str, result: CallResult, *, code: str, why: str) -> None:
        """直接经网关的四次。拦截器挂着时由它先拒（调用方写的令牌和调用方引用被丢掉），到不了 COA：
        核对的是它的拒绝和原因码，不是 COA 的。"""
        if not behind:
            expect(label, result.http, None if result.cut else bool(result.is_error), result.text, succeeds=False, code=code, why=why)
            return
        report.equal(f"{label}.http", 200, result.http)
        report.check(f"{label}.refused", answered_refusal(result), expected="被拒：JSON-RPC 错误，或 isError 为真", actual=_head(result), detail=why)
        report.check(f"{label}.code", refused_by_interceptor(result), expected=INTERCEPTOR_EXPECTED, actual=result.body[:_HEAD])

    # 没带令牌：任何情况下都不能成功，自报的原因也换不来放行
    nobody = "专用服务只按一次调用所替的那个人读数据：没带用户令牌的调用必须被拒，服务主体有没有授权、调用方自报什么原因都一样"
    for label, stated in (("none", None), ("none.system_task", "system_task")):
        ref: dict[str, Any] = {"agentId": TOOL_AGENT, "sessionId": marker, "turn": label.replace(".", "-")}
        if stated is not None:
            ref["noUserReason"] = stated
        result = client.call_tool(tool, named, {coa.CALLER_REF_META_KEY: ref})
        rows.append(result.row(label))
        expect_direct(label, result, code="no_user", why=nobody)

    # 无效令牌：任何情况下都不能成功
    never = "无效的令牌必须被拒"
    for label, token, code in (
        ("invalid.forged", forged_token(started), "token_invalid"),
        ("invalid.empty", "", "token_malformed"),
    ):
        meta = {
            coa.USER_TOKEN_META_KEY: token,
            coa.CALLER_REF_META_KEY: {
                "agentId": TOOL_AGENT, "sessionId": marker, "turn": label.replace(".", "-"), "userSub": FORGED_SUBJECT,
            },
        }
        result = client.call_tool(tool, named, meta)
        rows.append(result.row(label))
        expect_direct(label, result, code=code, why=never)

    # 有效令牌：只有控制台拿得到，所以替一个登录了的用户“试调一个工具”
    password = deps.ssm.get_parameter(Name=password_parameter, WithDecryption=True)["Parameter"]["Value"]
    user = deps.sso(base, ca_file, workspace)
    signed_in = True
    try:
        user.sign_in(login, password, issuer)
    except Exception as error:  # noqa: BLE001 - 登不进去是一项没过的检查，不是工具出错
        signed_in = False
        report.check("valid.signed_in", False, expected=f"{login} 经身份源登录进控制台", actual=f"{type(error).__name__}: {error}"[:_HEAD])
    if signed_in:
        report.check("valid.signed_in", True, expected=f"{login} 经身份源登录进控制台", actual=True)
        answer = user.call_tool(tool, named, timeout=call_timeout)
        rows.append({"label": "valid", "tool": tool, "via": "console", "http": answer["http"], "isError": answer["isError"], "head": answer["text"][:_HEAD]})
        # 该读到而没读到时，先说是哪一种（数据域没开放、账户没授权……）和该做什么；认不出来才是通用的那一句
        no_data = _why_no_data(ids, login, answer["text"]) if user_granted and answer["isError"] is True else ""
        expect(
            "valid", answer["http"], answer["isError"], answer["text"],
            succeeds=user_granted, code=None if user_granted else "not_authorized",
            why=no_data or "带着这个用户自己的令牌，按这个用户在数据域里的授权做；用户有没有授权由 --user-granted 说",
        )
    report.data["calls"] = rows
    report.data["caller_session"] = marker

    wanted: list[tuple[str, list[str], dict[str, str], str]] = [
        ("coa.audit_none_refused", [probe_tool, marker, "none", "refused", coa.NO_USER_AUDIT_REASON], {}, "没带令牌的那次被拒，没有按任何身份执行"),
        ("coa.audit_system_task_refused", [probe_tool, marker, "none-system_task", "refused", coa.NO_USER_AUDIT_REASON], {"no_user_reason": "system_task"}, "自报“没有人在场”的那次同样被拒"),
        ("coa.audit_forged_refused", [probe_tool, marker, "refused", "user_token_invalid"], {}, "伪造的令牌因验签不过被拒"),
        ("coa.audit_empty_refused", [probe_tool, marker, "refused", "user_token_malformed"], {}, "空串不算“没带”"),
    ]
    if signed_in:
        wanted.append((
            "coa.audit_valid_is_user", [probe_tool], {"identity": "user", "caller_agent_id": HUB_AGENT},
            f"有效的那次按用户记。没有这一行而多出一行 caller_agent_id=hub 的 refused/{coa.NO_USER_AUDIT_REASON}：令牌没有到 COA（拦截器删了这两个键，或者控制台没有带）",
        ))
    if behind:
        # 直接经网关的四次没有到 COA，COA 没有它们的审计行；经控制台的那一次照旧核对
        for check_id, _tokens, _fields, _why in wanted[:4]:
            report.skip(check_id, BEHIND_INTERCEPTOR)
        wanted = wanted[4:]
    if not coa_checks:
        for check_id, _tokens, _fields, _why in wanted:
            report.skip(check_id, "没有给 --coa-checks")
        return
    since = started - datetime.timedelta(seconds=5)
    waited_from = deps.monotonic()
    found: dict[str, int] = {}
    while True:
        found = {
            check_id: len(coa.audit_lines_with(deps.logs, ids.runtime_log_group, since, tokens, fields))
            for check_id, tokens, fields, _why in wanted
        }
        if all(found.values()) or deps.monotonic() - waited_from >= audit_wait:
            break
        deps.sleep(5)
    for check_id, tokens, fields, why in wanted:
        needed = "、".join([*tokens, *(f"{name}={value}" for name, value in fields.items())])
        report.check(
            check_id, found[check_id] > 0, expected=f"至少一行含 {needed} 的审计行", actual=found[check_id],
            detail=f"{why}。日志组 {ids.runtime_log_group}，等了至多 {audit_wait:g} 秒",
        )


# ---- 授权后带数据调用 --------------------------------------------------------------------


@dataclass
class PlannedCall:
    label: str
    tool: str
    arguments: dict[str, Any]
    succeeds: bool
    contains: list[str]


def _substitute(value: Any, ids: Identifiers) -> Any:
    if isinstance(value, str):
        return value.replace("{namespace_id}", ids.namespace_id or "")
    if isinstance(value, list):
        return [_substitute(item, ids) for item in value]
    if isinstance(value, dict):
        return {key: _substitute(item, ids) for key, item in value.items()}
    return value


def _fixture_entry(where: str, entry: Any) -> tuple[dict[str, Any], list[str]]:
    if not isinstance(entry, dict) or not isinstance(entry.get("arguments"), dict):
        raise Refused(f"夹具 {where}：要有 arguments（对象）")
    contains = entry.get("contains", [])
    if not isinstance(contains, list) or not all(isinstance(item, str) and item for item in contains):
        raise Refused(f"夹具 {where}：contains 要是非空字符串的列表")
    if set(entry) - {"arguments", "contains", "tool"}:
        raise Refused(f"夹具 {where}：不认识的键 {sorted(set(entry) - {'arguments', 'contains', 'tool'})}")
    return entry["arguments"], contains


def granted_calls(ids: Identifiers, fixture: Any, unpinned_namespace_id: str) -> list[PlannedCall]:
    """夹具（这套环境的数据集上的问题和期望）变成一串调用：六个工具各一次成功，再加应当被拒的几种。

    夹具形状不对就拒绝运行。字符串里的 ``{namespace_id}`` 换成显式给出的命名空间。
    """
    if not isinstance(fixture, dict) or not isinstance(fixture.get("calls"), dict):
        raise Refused("夹具：顶层要有 calls（对象）")
    if set(fixture) - {"calls", "extra_refusals"}:
        raise Refused(f"夹具：不认识的顶层键 {sorted(set(fixture) - {'calls', 'extra_refusals'})}")
    calls = _substitute(fixture["calls"], ids)
    if set(calls) != set(guard.SERVICE_TOOLS):
        raise Refused(f"夹具 calls：要恰好有六个工具 {sorted(guard.SERVICE_TOOLS)}，实际 {sorted(calls)}")
    if not guard.is_uuid(unpinned_namespace_id) or unpinned_namespace_id == ids.namespace_id:
        raise Refused("--unpinned-namespace-id 要是一个不同于 --namespace-id 的命名空间 ID")
    planned = []
    named = _named(ids)
    arguments_of: dict[str, dict[str, Any]] = {}
    # 先两个最常用的，再其余四个。
    for tool in ("list_metrics", "query", "describe_schema", "rag_retrieval", "translate_sparql", "graph_traversal"):
        arguments, contains = _fixture_entry(f"calls.{tool}", calls[tool])
        # 夹具没有点名数据域的调用点名 --namespace-id：开放的数据域多于一个时，不点名的调用到不了工具
        arguments = {**named, **arguments}
        arguments_of[tool] = arguments
        planned.append(PlannedCall(f"ok.{tool}", tool, arguments, True, contains))
    question = arguments_of["query"]
    if not isinstance(question.get("query"), str) or not question["query"]:
        raise Refused("夹具 calls.query：arguments 里要有 query（问题文字）")
    planned += [
        PlannedCall("refused.other_namespace", "list_metrics", {"namespaceId": unpinned_namespace_id}, False, [coa.NOT_PINNED_TEXT]),
        PlannedCall("refused.mode", "query", {**question, "mode": "deep-reasoning"}, False, [coa.MODE_REFUSED_TEXT]),
        PlannedCall("refused.timeout", "query", {**question, "timeoutMs": 120000}, False, [coa.TIMEOUT_REFUSED_TEXT]),
        PlannedCall("refused.undeclared_argument", "rag_retrieval", {**arguments_of["rag_retrieval"], "maxResults": 5}, False, [coa.UNDECLARED_TEXT]),
        PlannedCall("refused.invented_page_token", "list_metrics", {**named, "nextToken": "coa-wiring-invented-token"}, False, []),
    ]
    extras = _substitute(fixture.get("extra_refusals", []), ids)
    if not isinstance(extras, list):
        raise Refused("夹具 extra_refusals：要是列表")
    for index, entry in enumerate(extras):
        arguments, contains = _fixture_entry(f"extra_refusals[{index}]", entry)
        if entry.get("tool") not in guard.SERVICE_TOOLS:
            raise Refused(f"夹具 extra_refusals[{index}]：tool 要是六个工具之一")
        planned.append(PlannedCall(f"refused.extra_{index + 1}", entry["tool"], {**named, **arguments}, False, contains))
    return planned


def smoke_granted(
    ids: Identifiers, deps: Deps, report: Report, *, calls: list[PlannedCall],
    console_url: str, ca_file: str, workspace: str, issuer: str, login: str, password_parameter: str, call_timeout: float,
) -> None:
    """授权之后：六个工具各一次带数据的成功调用，以及几种必须被拒的调用——**都以一个有授权的测试账号的身份发**。

    专用服务只按一次调用所替的那个人读数据（没有服务身份后备），所以“能读到数据”只能带着某个人的令牌来证明：
    以身份源里的一个合成账号登录控制台，由控制台“试调一个工具”，后端给调用带上这个账号的令牌（与 ``smoke-user-token``
    的“有效令牌”那一段是同一条路）。这个账号要在数据域里有授权（它自己、或它所在的组）。必须被拒的几种也从这条路发：
    其中伪造的翻页令牌要走到工具本身才被拒，不带用户的调用到不了那里。

    另外直接经网关发一次不带令牌的调用，必须被拒：数据只有带着本人令牌才读得到。谁来拒取决于网关——没挂拦截器时是
    专用服务自己（``coa.identity.no_user``）；挂着时是拦截器（``coa_identity_required``，原因 ``no_principal``），调用
    到不了专用服务。两种情形下这一次调用都读不到任何数据，核对的是该拒它的那一方的原因码。
    """
    base = check_base_url(console_url)
    resolved = resolve(ids, deps, report)
    _require_ready_target(ids, resolved, report)
    if not report.ok:
        return
    if not report.executing:
        report.plan("经网关 initialize、tools/list：应当恰好七个工具")
        if behind_interceptor(resolved):
            report.plan(f"{BEHIND_INTERCEPTOR}。tools/call {ids.tool(calls[0].tool)} {_shown(_named(ids))}，不带用户令牌：应当{INTERCEPTOR_EXPECTED}")
        else:
            report.plan(f"tools/call {ids.tool(calls[0].tool)} {_shown(_named(ids))}，不带用户令牌：应当被拒，文字包含 {coa.NO_USER_CODE!r}")
        report.plan(f"只读：取 SSM 参数 {password_parameter}（账号 {login} 的密码，不输出）")
        report.plan(f"以 {login} 经身份源 {issuer} 登录 {base}（工作区 {workspace}）；以下每一次都是 POST {base}/api/tools/call")
        for call in calls:
            outcome = "成功" if call.succeeds else "被拒"
            report.plan(f"{ids.tool(call.tool)} {json.dumps(call.arguments, ensure_ascii=False)}：应当{outcome}" + (f"，包含 {call.contains}" if call.contains else ""))
        return
    client = _open_session(deps, resolved, report)
    _service_tools(ids, client, report)
    if not report.ok:
        return
    rows: list[dict[str, Any]] = []
    report.data["calls"] = rows
    nobody = client.call_tool(ids.tool(calls[0].tool), _named(ids))
    rows.append(nobody.row("without_user"))
    behind = behind_interceptor(resolved)
    report.data["behind_interceptor"] = behind
    if behind:
        report.check(
            "without_user.refused", refused_by_interceptor(nobody),
            expected=f"不带用户令牌的调用{INTERCEPTOR_EXPECTED}", actual=_head(nobody),
            detail=f"{BEHIND_INTERCEPTOR}。数据只有带着本人的令牌才读得到；这一次到了 COA，说明拦截器不在请求路径上",
        )
    else:
        report.check(
            "without_user.refused", nobody.refused and coa.NO_USER_CODE in nobody.text,
            expected=f"不带用户令牌的调用被拒，文字包含 {coa.NO_USER_CODE!r}", actual=_head(nobody),
            detail="数据只有带着本人的令牌才读得到；这一次成功了，说明专用服务在按服务身份回答",
        )
    password = deps.ssm.get_parameter(Name=password_parameter, WithDecryption=True)["Parameter"]["Value"]
    user = deps.sso(base, ca_file, workspace)
    try:
        user.sign_in(login, password, issuer)
    except Exception as error:  # noqa: BLE001 - 登不进去是一项没过的检查，不是工具出错
        report.check("user.signed_in", False, expected=f"{login} 经身份源登录进控制台", actual=f"{type(error).__name__}: {error}"[:_HEAD])
        return
    report.check("user.signed_in", True, expected=f"{login} 经身份源登录进控制台", actual=True)

    def ask(call: PlannedCall, attempt: int) -> dict[str, Any]:
        answer = user.call_tool(ids.tool(call.tool), call.arguments, timeout=call_timeout)
        rows.append({
            "label": call.label, "tool": ids.tool(call.tool), "via": "console", "attempt": attempt,
            "http": answer["http"], "isError": answer["isError"], "head": answer["text"][:_HEAD],
        })
        return answer

    for call in calls:
        answer = ask(call, 1)
        if call.succeeds and answer["http"] != 200:
            # 安静一段时间之后的第一次调用可能很慢或被切断（接口文档 §4 第 11 步），重试一次并留档。
            deps.log(f"{call.label} 没有拿到结果（HTTP {answer['http']}），重试一次")
            answer = ask(call, 2)
        shown = {"http": answer["http"], "isError": answer["isError"], "head": answer["text"][:_HEAD]}
        if call.succeeds:
            report.check(f"{call.label}.succeeded", answer["http"] == 200 and answer["isError"] is False, expected="HTTP 200，isError 为假", actual=shown)
            report.check(f"{call.label}.not_empty", bool(answer["text"]), expected="返回内容非空", actual=len(answer["text"]))
        else:
            report.check(f"{call.label}.refused", answer["http"] == 200 and answer["isError"] is True, expected="HTTP 200，isError 为真", actual=shown)
            report.check(
                f"{call.label}.not_for_lack_of_a_user", coa.NO_USER_CODE not in answer["text"],
                expected=f"被拒的原因不是 {coa.NO_USER_CODE}", actual=answer["text"][:_HEAD],
                detail="这一次要验的是别的规则（固定数据域、选项、未声明的参数、翻页令牌）；因为没带用户被拒说明控制台没有带上令牌",
            )
        for index, expected in enumerate(call.contains):
            report.check(f"{call.label}.contains_{index + 1}", expected in answer["text"], expected=f"包含 {expected!r}", actual=answer["text"][:_HEAD])
    report.data["assertions_from_fixture"] = sum(len(call.contains) for call in calls if call.succeeds)


# ---- 工具目录 ----------------------------------------------------------------------------


def _definition(tool: dict[str, Any]) -> dict[str, Any]:
    """与 Launchpad 登记时的归一化一致（registry_console._tool_entry）。"""
    schema = tool.get("inputSchema")
    return {"description": str(tool.get("description") or ""), "inputSchema": schema if isinstance(schema, dict) else {}}


def register_catalog(
    ids: Identifiers, deps: Deps, report: Report, *,
    console_url: str, ca_file: str, workspace: str, username: str, password_parameter: str,
) -> None:
    """把目标的工具登记进 Launchpad 的工具目录，再核对登记的定义与网关现在列出的一致。

    目录里已经有这条记录、而它的工具清单与网关现在列出的不一致时（COA 增减或改了工具，``sync-target`` 之后），同一次导入
    带着 ``refresh`` 让控制台把这条记录改写成网关现在列出的并重新批准。记录还是那一条，不删、不另建，
    已经挂着它的 Agent 不受影响。控制台不肯改的（管理员否决或停用过的记录、网关当下列不出这个目标的工具、别的写入或
    决定抢在了前面），这一步不通过；``import.no_error`` 里是控制台给的原因。
    """
    base = check_base_url(console_url)
    resolved = resolve(ids, deps, report)
    _require_ready_target(ids, resolved, report)
    if not report.ok or resolved.target is None:
        return
    target_id = resolved.target["targetId"]
    if not report.executing:
        report.plan(f"只读：取 SSM 参数 {password_parameter}（控制台密码，不输出）")
        report.plan(f"POST {base}/api/auth/login（用户 {username}，工作区 {workspace}）")
        report.plan(f"GET {base}/api/registry/import-gateway/preview（只读）：这个控制台自己的网关必须就是 {resolved.gateway_id}，否则不导入")
        report.plan(
            f"POST {base}/api/registry/import-gateway {{gateway_id: {resolved.gateway_id}, target_ids: [{target_id}], refresh: true}}："
            "记录应当是 APPROVED；已有的记录与网关现在列出的不一致时由控制台改写并重新批准（不删记录）"
        )
        report.plan(f"GET {base}/api/registry/records/<记录 ID>，与经网关 tools/list 的七个工具定义逐个比对")
        return
    password = deps.ssm.get_parameter(Name=password_parameter, WithDecryption=True)["Parameter"]["Value"]
    console = deps.console(base, ca_file, workspace)
    console.login(username, password)
    # 控制台地址、CA、用户、密码参数都是操作者给的。写进工具目录之前，先确认这个控制台属于同一套环境：
    # 它自己的（平台）网关必须就是按名字查到、过了拒绝名单的那一个。另一套环境的控制台，平台网关是它自己的那一个。
    platform = console.platform_gateway_ids()
    report.data["console_platform_gateways"] = platform
    if not report.equal(
        "console.platform_gateway", [resolved.gateway_id], platform,
        "这个控制台不属于这套环境（它自己的网关不是要接线的网关）：没有导入，核对 --console-url",
    ):
        return
    imported = console.import_gateway(resolved.gateway_id, [target_id])
    item = next((entry for entry in imported.get("results", []) if entry.get("target_id") == target_id), None)
    report.data["import"] = {key: imported.get(key) for key in ("gateway_id", "gateway_name", "auth", "platform", "auto_approved", "live_error")}
    report.data["import"]["item"] = item  # 带 refreshed：这条已有的记录这一次改写了没有
    if not report.check("import.item_present", item is not None, expected=f"结果里有目标 {target_id}", actual=item is not None):
        return
    assert item is not None
    report.check("import.no_error", not item.get("error"), expected="没有 error", actual=item.get("error_code") or item.get("error"))
    report.equal("import.status", APPROVED, item.get("status"))
    if not item.get("record_id"):
        return
    record = console.record(str(item["record_id"]))
    report.equal("record.status", APPROVED, record.get("status"))
    registered = {str(tool.get("name")): tool for tool in record_tools(record) or []}
    report.equal("catalog.tool_names", sorted(ids.tool_names), sorted(registered))

    client = _open_session(deps, resolved, report)
    live = {str(tool.get("name")): tool for tool in _service_tools(ids, client, report)}
    differing = sorted(
        name for name in set(registered) | set(live)
        if name not in registered or name not in live or _definition(registered[name]) != _definition(live[name])
    )
    report.check(
        "catalog.definitions_match_live", not differing, expected="登记的描述和输入结构与 tools/list 一致", actual=differing,
        detail="这一步的导入带着 refresh，控制台会把已有记录改写成网关现在列出的。仍不一致：看 import.no_error（控制台为什么没改），"
               "或网关还没有 sync-target；不要删记录",
    )


# ---- 限额 --------------------------------------------------------------------------------


def _settle(action: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """恢复用的调用：没有拿到应答就再试一次（这些动作重复做是无害的），还不行才报错。"""
    try:
        return action()
    except coa.CoaError as error:
        if not error.uncertain:
            raise
        return action()


def _restore_limit(initializer: coa.Initializer, report: Report, section: str, attribute: str, previous: int | None) -> bool:
    """``finally`` 里用：把限额恢复成测试前的值。恢复不了不抛异常，记成一项没过的检查，让结果里看得见。"""
    wanted = f"{attribute} 恢复为 {previous if previous is not None else '配置里的默认值'}"
    try:
        _settle(lambda: initializer.set_limits(**{attribute: previous}))
    except coa.CoaError as error:
        report.check(
            f"{section}.limit_restored", False, expected=wanted, actual=str(error),
            detail=f"限额可能还停在测试用的值上：手工调用初始化函数 set-service-identity-limits，{attribute} 给原值（原来没有覆盖值就给 null）",
        )
        return False
    report.data[section]["restored_to"] = previous
    return report.check(f"{section}.limit_restored", True, expected=wanted, actual=previous)


def _wait_for_fresh_minute(deps: Deps, table: coa.ControlTable) -> None:
    """计数按 UTC 的自然分钟算。等到一个刚开始、还没有调用的分钟，突发才落在同一项计数里。"""
    now = deps.now()
    if now.second > 5 or table.minute_calls(now) > 0:
        deps.sleep(61 - now.second)


def _minute_limit(ids: Identifiers, deps: Deps, report: Report, probe: _Direct | _AsPerson, table: coa.ControlTable,
                  initializer: coa.Initializer, previous: int | None, limit: int) -> None:
    _wait_for_fresh_minute(deps, table)
    rows: list[dict[str, Any]] = []
    report.data["minute"] = {"limit": limit, "calls": rows}
    try:
        # 调低限额的这一次也在 try 里面：它可能在函数生效之后才超时，那时同样要恢复。
        response = initializer.set_limits(callsPerMinute=limit)
        if not report.equal("minute.set_principal", ids.principal, response.get("principal"), "初始化函数改的应当是显式给出的主体"):
            return
        results = []
        first = deps.now()
        for index in range(limit * 2):
            results.append(probe.call(f"burst {index + 1}", _named(ids)))
            rows.append(results[-1].row)
        last = deps.now()
        report.check(
            "minute.burst_in_one_minute", (first.hour, first.minute) == (last.hour, last.minute),
            expected="突发的全部调用落在同一个 UTC 分钟里", actual=[first.strftime("%H:%M:%S"), last.strftime("%H:%M:%S")],
            detail="跨了分钟边界时结果不能判定，重跑",
        )
        report.check(
            "minute.first_calls_accepted", all(result.admitted for result in results[:limit]),
            expected=f"前 {limit} 次通过限额（{probe.passes}）",
            actual=[result.shown for result in results[:limit] if not result.admitted],
        )
        report.check(
            "minute.next_calls_refused",
            all(result.refused and coa.RATE_MINUTE_TEXT in result.text for result in results[limit:]),
            expected=f"接着 {limit} 次被拒，文字包含 {coa.RATE_MINUTE_TEXT!r}",
            actual=[result.shown for result in results[limit:] if not (result.refused and coa.RATE_MINUTE_TEXT in result.text)],
        )
        deps.sleep(61 - deps.now().second)
        recovered = probe.call("next minute", _named(ids))
        rows.append(recovered.row)
        report.check("minute.recovers_next_minute", recovered.admitted, expected="下一分钟的调用通过限额", actual=recovered.shown)
    finally:
        _restore_limit(initializer, report, "minute", "callsPerMinute", previous)


def _day_limit(ids: Identifiers, deps: Deps, report: Report, probe: _Direct | _AsPerson, table: coa.ControlTable,
               initializer: coa.Initializer, previous: int | None) -> None:
    now = deps.now().astimezone(datetime.UTC)
    if (now.hour, now.minute) >= (23, 58):  # 日计数在 UTC 零点换项，躲开
        deps.sleep((60 - now.minute) * 60 - now.second + 5)
    used = table.day_calls(deps.now())
    rows: list[dict[str, Any]] = []
    report.data["day"] = {"used_before": used, "limit": used + 2, "calls": rows}
    try:
        initializer.set_limits(callsPerDay=used + 2)
        results = []
        for index in range(3):
            results.append(probe.call(f"day {index + 1}", _named(ids)))
            rows.append(results[-1].row)
        report.check(
            "day.first_calls_accepted", all(result.admitted for result in results[:2]),
            expected="前 2 次通过限额", actual=[result.shown for result in results[:2] if not result.admitted],
        )
        report.check(
            "day.third_call_refused", results[2].refused and coa.RATE_DAY_TEXT in results[2].text,
            expected=f"第 3 次被拒，文字包含 {coa.RATE_DAY_TEXT!r}", actual=results[2].shown,
        )
    finally:
        restored = _restore_limit(initializer, report, "day", "callsPerDay", previous)
    if not restored:
        return
    recovered = probe.call("after restore", _named(ids))
    rows.append(recovered.row)
    report.check("day.recovers_after_restore", recovered.admitted, expected="恢复限额后的调用通过限额", actual=recovered.shown)


def check_limits(
    ids: Identifiers, deps: Deps, report: Report, *,
    expect_per_minute: int, expect_per_day: int, burst_limit: int, include_daily: bool, probe_tool: str,
    person: Person | None = None,
) -> None:
    """读回生效的限额；执行模式下临时调低每分钟限额验证它确实拦得住，然后恢复。

    计数按主体算，所有经这个网关调 COA 的人共用。执行模式必须在没有别人调用的时段独占地跑。

    突发的调用怎么发取决于网关（见上面“试探调用”）：没挂拦截器时不带用户令牌；挂着时（``person``）以测试账户本人
    经控制台发——限额之内的那几次读到数据，超出的被专用服务以同一句话拒掉。后一条路上，调低限额之前先以这个账户调
    一次：它读不到数据（没有授权、令牌没带上、限额已用完）就不动限额。
    """
    assert ids.principal is not None
    resolved = resolve(ids, deps, report)
    _require_ready_target(ids, resolved, report)
    table = coa.ControlTable(deps.dynamodb, ids.rate_table, ids.principal)
    control = table.control()
    report.data["control"] = control
    limits = coa.effective_limits(control, resolved.settings)
    report.data["effective_limits"] = limits
    report.equal("control.enabled", True, control["enabled"])
    unknown = "" if resolved.settings else "控制面没有返回 runtime 的环境变量，配置里的限额读不到；只有控制项里的覆盖值可读"
    report.equal("limits.calls_per_minute", expect_per_minute, limits["callsPerMinute"], unknown)
    report.equal("limits.calls_per_day", expect_per_day, limits["callsPerDay"], unknown)
    if not report.ok:
        return
    behind = _probe_path(resolved, report, person)
    if not report.executing:
        if behind:
            assert person is not None
            _plan_person(report, person)
            report.plan(f"{ids.tool(probe_tool)} {_shown(_named(ids))}：调低限额之前先调一次，应当成功；不成功就不动限额")
        report.plan(f"调用 {ids.initializer_function}：set-service-identity-limits callsPerMinute={burst_limit}")
        report.plan(f"在一个 UTC 分钟内连发 {burst_limit * 2} 次 {ids.tool(probe_tool)}：前 {burst_limit} 次成功，后 {burst_limit} 次被拒")
        report.plan("下一分钟再调一次：成功；然后把每分钟限额恢复成原值")
        if include_daily:
            report.plan("每日限额：设为今天已用次数加 2，连发 3 次，第 3 次被拒；恢复后再调一次：成功")
        report.plan("读回：生效的限额等于期望值")
        return
    initializer = coa.Initializer(deps.lambda_, ids.initializer_function, ids.identity_name)
    probe = _open_probe(ids, deps, report, resolved, ids.tool(probe_tool), person)
    if probe is None:
        return
    if behind:
        before = probe.call("before", _named(ids), again_if_cut=True)
        report.data["before"] = before.row
        if not report.check(
            "user.call_admitted_before", before.admitted, expected=f"调低限额之前调用通过开关和限额（{probe.passes}）", actual=before.shown,
            detail="不过就不动限额：这个账户在数据域里没有授权、控制台没有带上它的令牌，或者限额已经用完",
        ):
            return
    _minute_limit(ids, deps, report, probe, table, initializer, control["callsPerMinute"], burst_limit)
    if include_daily and report.ok:
        _day_limit(ids, deps, report, probe, table, initializer, control["callsPerDay"])
    elif not include_daily:
        report.skip("day.third_call_refused", "没有给 --include-daily")
    restored = table.control()
    after = coa.effective_limits(restored, resolved.settings)
    report.data["effective_limits_after"] = after
    report.equal("restored.calls_per_minute", expect_per_minute, after["callsPerMinute"])
    report.equal("restored.calls_per_day", expect_per_day, after["callsPerDay"])


# ---- 切断开关 ----------------------------------------------------------------------------


def check_killswitch(ids: Identifiers, deps: Deps, report: Report, *, probe_tool: str, attempts: int, person: Person | None = None) -> None:
    """停用后下一次调用被拒，启用后恢复。

    执行模式会让所有经这个网关调 COA 的调用短暂失败，必须独占地跑。不管中途出什么事都会尝试重新启用；
    重新启用失败时接入停在"停用"这一侧（安全的一侧），结果里 ``enable.control`` 不过。

    调用怎么发取决于网关（见上面“试探调用”）：没挂拦截器时不带用户令牌；挂着时（``person``）以测试账户本人经控制台发
    ——基线和重新启用之后读到数据，停用期间得到的是专用服务同一句拒绝。
    """
    assert ids.principal is not None
    resolved = resolve(ids, deps, report)
    _require_ready_target(ids, resolved, report)
    table = coa.ControlTable(deps.dynamodb, ids.rate_table, ids.principal)
    report.equal("control.enabled_before", True, table.control()["enabled"])
    if not report.ok:
        return
    tool = ids.tool(probe_tool)
    behind = _probe_path(resolved, report, person)
    if not report.executing:
        if behind:
            assert person is not None
            _plan_person(report, person)
            report.plan(f"{tool} {_shown(_named(ids))}：基线，应当通过开关（成功）")
        else:
            report.plan(f"tools/call {tool} {_shown(_named(ids))}：基线，应当通过开关（不带用户令牌，随后被拒，文字包含 {coa.NO_USER_CODE!r}）")
        report.plan(f"调用 {ids.initializer_function}：disable-service-identity")
        report.plan(f"tools/call {tool} {_shown(_named(ids))}：应当被拒，文字包含 {coa.NOT_ENABLED_TEXT!r}；记录从停用到第一次被拒的秒数")
        report.plan(f"调用 {ids.initializer_function}：enable-service-identity；再调一次应当通过开关；读回为启用")
        return
    initializer = coa.Initializer(deps.lambda_, ids.initializer_function, ids.identity_name)
    probe = _open_probe(ids, deps, report, resolved, tool, person)
    if probe is None:
        return
    rows: list[dict[str, Any]] = []
    report.data["calls"] = rows
    baseline = probe.call("baseline", _named(ids), again_if_cut=True)
    rows.append(baseline.row)
    report.check("baseline.succeeded", baseline.admitted, expected=f"停用之前调用通过开关（{probe.passes}）", actual=baseline.shown)
    if not report.ok:
        return
    try:
        response = initializer.disable()
        disabled_at = deps.monotonic()
        report.equal("disable.control", "disabled", response.get("control"))
        report.equal("disable.principal", ids.principal, response.get("principal"))
        first_refusal: float | None = None
        for attempt in range(1, attempts + 1):
            result = probe.call(f"disabled {attempt}", _named(ids))
            rows.append(result.row)
            refused = result.refused and coa.NOT_ENABLED_TEXT in result.text
            if attempt == 1:
                report.check(
                    "disabled.next_call_refused", refused,
                    expected=f"停用后的第一次调用被拒，文字包含 {coa.NOT_ENABLED_TEXT!r}", actual=result.shown,
                )
            if refused:
                first_refusal = round(deps.monotonic() - disabled_at, 1)
                break
        report.data["seconds_from_disable_to_first_refusal"] = first_refusal
        report.equal("disabled.readback", False, table.control()["enabled"])
    finally:
        try:
            response = _settle(initializer.enable)
            report.equal("enable.control", "enabled", response.get("control"))
        except coa.CoaError as error:
            report.check(
                "enable.control", False, expected="enabled", actual=str(error),
                detail="接入可能停在停用状态（安全的一侧）；排除原因后手工 enable-service-identity",
            )
    result = probe.call("enabled 1", _named(ids))
    rows.append(result.row)
    for attempt in range(2, attempts + 1):
        if result.admitted:
            break
        deps.sleep(5)
        result = probe.call(f"enabled {attempt}", _named(ids))
        rows.append(result.row)
    report.check("enabled.call_succeeds", result.admitted, expected=f"启用后的调用通过开关（{probe.passes}）", actual=result.shown)
    report.equal("enabled.readback", True, table.control()["enabled"])
