"""COA 一侧：初始化函数的四个动作（改限额、停用、启用、写开放的数据域），以及计数表和审计日志的只读读取。

名字的公式取自 COA 的接口文档 ``coa/docs/cn/interfaces/mcp-service-identity.md``：
初始化函数 ``<前缀>-<环境>-idp-init``，计数表 ``<前缀>-<环境>-mcp-service-calls``，
主体的控制项是 ``pk=SERVICE#<主体>``、``sk=CONTROL``，计数项是 ``MIN#<年月日时分>`` 和 ``DAY#<年月日>``（UTC）。
专用服务开放哪些数据域（接口文档 §2b）也在控制项里：属性 ``namespaces``，一个字符串集合；runtime 每次调用都读它。
"""

from __future__ import annotations

import datetime
import json
from typing import Any

#: 专用服务对调用方说的话（COA:packages/mcp-server/src/coa_mcp/service_mode.py、auth/grant_resolver.py）。
NOT_ENABLED_TEXT = "This service identity is not enabled"
RATE_MINUTE_TEXT = "Rate limit reached; retry in a minute"
RATE_DAY_TEXT = "Daily call limit reached; try again tomorrow"
#: 没带用户令牌的调用一律被拒（接口文档 §3a：没有服务身份后备，服务主体有没有授权都一样）。
#: 文本只有这个代码和一句话，不含主体和命名空间的标识：工具的错误文本会给到调用方的模型和用户，是谁、在哪个
#: 命名空间只记在 COA 的审计行里。这次拒绝发生在启用开关和限额之后，所以它也说明“开关开着、计数可写”。
NO_USER_CODE = "coa.identity.no_user"
#: 上面这次拒绝在审计行里的原因。
NO_USER_AUDIT_REASON = "user_token_missing"
NOT_PINNED_TEXT = "does not serve the requested namespace"
#: 开放的数据域多于一个、调用又没有点名数据域时的拒绝（专用服务先看这一项，后看身份）。
NAMESPACE_REQUIRED_TEXT = "namespaceId is required"
#: 1.0.11 起，同样的调用在验过身份之后不再被拒，答的是一份可选的数据域清单（工具结果不是错误）：带着这个键。
NAMESPACE_CHOICE_TEXT = '"namespaceRequired": true'
#: 控制项里没有开放任何数据域（或那一项不是一组数据域 ID）时，每一次调用得到的拒绝。
NO_PIN_TEXT = "This service endpoint serves no namespace"
NO_PIN_AUDIT_REASON = "no_namespace_pin"
MODE_REFUSED_TEXT = "mode is not available on this endpoint"
TIMEOUT_REFUSED_TEXT = "timeoutMs may not exceed"
UNDECLARED_TEXT = "Unknown argument"
AUDIT_EVENT = "mcp_service_call"

#: 最终用户身份（接口文档 §3a；COA:packages/mcp-server/src/coa_mcp/end_user.py）。
USER_TOKEN_META_KEY = "coa/user-token"  # noqa: S105 - 键名，不是令牌
CALLER_REF_META_KEY = "coa/caller-ref"
IDENTITY_CODE_PREFIX = "coa.identity."
#: 调用方看到的代码 → 审计行里的原因。
IDENTITY_AUDIT_REASON = {
    "token_malformed": "user_token_malformed",
    "token_invalid": "user_token_invalid",
    "no_user": NO_USER_AUDIT_REASON,
    "not_authorized": "no_grant",
}

#: runtime 的环境变量里与接线有关的几项（都不是密钥）。
ENV_PRINCIPAL = "MCP_SERVICE_PRINCIPAL"
ENV_RATE_TABLE = "MCP_SERVICE_RATE_TABLE"
ENV_CALLS_PER_MINUTE = "MCP_SERVICE_CALLS_PER_MINUTE"
ENV_CALLS_PER_DAY = "MCP_SERVICE_CALLS_PER_DAY"
#: 身份配置里没有写限额时的代码默认值（接口文档 §2）。
CODE_DEFAULT_CALLS_PER_MINUTE = 120
CODE_DEFAULT_CALLS_PER_DAY = 10_000


class CoaError(Exception):
    """COA 一侧的调用失败了（初始化函数报错、应答不是预期的形状、调用本身没有完成）。

    ``uncertain`` 为真表示调用没有拿到应答（超时、连接断开、客户端报错）：函数可能已经生效，也可能没有。
    """

    def __init__(self, message: str, *, uncertain: bool = False) -> None:
        super().__init__(message)
        self.uncertain = uncertain


class Initializer:
    """直接调用初始化函数。载荷和应答里都没有密钥。"""

    def __init__(self, lambda_client: Any, function_name: str, identity_name: str) -> None:
        self._lambda = lambda_client
        self._function = function_name
        self._name = identity_name

    def _invoke(self, action: str, **arguments: Any) -> dict[str, Any]:
        event = {"action": action, "name": self._name, **arguments}
        try:
            response = self._lambda.invoke(FunctionName=self._function, Payload=json.dumps(event).encode())
            payload = response.get("Payload")
            raw = payload.read() if hasattr(payload, "read") else payload
        except Exception as error:  # noqa: BLE001 - 客户端的任何报错都包成 CoaError，调用方只认这一种
            raise CoaError(
                f"{self._function} {action}: {type(error).__name__}: {error}（没有拿到应答，这次调用可能已经生效："
                f"先看函数的日志 /aws/lambda/{self._function} 再决定要不要重跑）",
                uncertain=True,
            ) from error
        try:
            document = json.loads(raw or b"null")
        except ValueError as error:
            raise CoaError(f"{self._function} {action}: 应答不是 JSON") from error
        if response.get("FunctionError") or not isinstance(document, dict):
            message = document.get("errorMessage") if isinstance(document, dict) else document
            raise CoaError(f"{self._function} {action}: {message}")
        return document

    def set_limits(self, **limits: int | None) -> dict[str, Any]:
        """``callsPerMinute`` / ``callsPerDay``；``None`` 表示恢复配置里的默认值。"""
        return self._invoke("set-service-identity-limits", **limits)

    def disable(self) -> dict[str, Any]:
        return self._invoke("disable-service-identity")

    def enable(self) -> dict[str, Any]:
        return self._invoke("enable-service-identity")

    def set_namespaces(self, *, namespaces: list[str], expected: list[str], by: str) -> dict[str, Any]:
        """把开放的数据域写成 ``namespaces``（空列表是清空）。

        条件写入：控制项里现在的值必须等于 ``expected``（空列表表示现在没有），否则函数不写、报错。
        ``by`` 是谁在改，由调用方自报，函数把它连同改之前和改之后的值记进自己的日志。
        """
        return self._invoke("set-service-identity-namespaces", namespaces=namespaces, expected=expected, by=by)


def _number(item: dict[str, Any], attribute: str) -> int | None:
    raw = (item.get(attribute) or {}).get("N")
    return int(raw) if raw is not None else None


class ControlTable:
    """计数表的只读视图：控制项和两个计数。"""

    def __init__(self, dynamodb: Any, table: str, principal: str) -> None:
        self._dynamodb = dynamodb
        self._table = table
        self._partition = {"S": f"SERVICE#{principal}"}

    def _item(self, sort_key: str) -> dict[str, Any] | None:
        response = self._dynamodb.get_item(
            TableName=self._table, Key={"pk": self._partition, "sk": {"S": sort_key}}, ConsistentRead=True
        )
        return response.get("Item")

    def control(self) -> dict[str, Any]:
        item = self._item("CONTROL")
        if item is None:
            item = {}
        raw = item.get("namespaces")
        listed = raw.get("SS") if isinstance(raw, dict) and set(raw) == {"SS"} else None
        well_formed = raw is None or (isinstance(listed, list) and bool(listed) and all(isinstance(entry, str) for entry in listed))
        return {
            "exists": bool(item),
            "enabled": item.get("enabled") == {"BOOL": True},
            # 开放的数据域：没有就是空列表。那一项不是字符串集合（被人手工改过）时 namespacesMalformed 为真，
            # runtime 对这样的控制项拒绝一切调用。
            "namespaces": sorted(listed) if well_formed and listed else [],
            "namespacesMalformed": not well_formed,
            "namespacesSetAt": _number(item, "namespacesSetAt"),
            "namespacesSetBy": (item.get("namespacesSetBy") or {}).get("S"),
            "callsPerMinute": _number(item, "callsPerMinute"),
            "callsPerDay": _number(item, "callsPerDay"),
            "verifiedRuntimeArn": (item.get("verifiedRuntimeArn") or {}).get("S"),
            "verifiedCallerRoleArn": (item.get("verifiedCallerRoleArn") or {}).get("S"),
            "verifiedAt": _number(item, "verifiedAt"),
        }

    def minute_calls(self, moment: datetime.datetime) -> int:
        item = self._item(moment.astimezone(datetime.UTC).strftime("MIN#%Y%m%d%H%M"))
        return (_number(item, "calls") or 0) if item else 0

    def day_calls(self, moment: datetime.datetime) -> int:
        item = self._item(moment.astimezone(datetime.UTC).strftime("DAY#%Y%m%d"))
        return (_number(item, "calls") or 0) if item else 0


def runtime_settings(runtime: dict[str, Any]) -> dict[str, Any] | None:
    """runtime 的环境变量里与接线有关的几项；控制面没有返回环境变量时是 ``None``。"""
    env = runtime.get("environmentVariables")
    if not isinstance(env, dict) or ENV_PRINCIPAL not in env:
        return None

    def limit(name: str, default: int) -> int:
        raw = env.get(name)
        return int(raw) if raw not in (None, "") else default

    return {
        "principal": env.get(ENV_PRINCIPAL),
        "rateTable": env.get(ENV_RATE_TABLE),
        "callsPerMinute": limit(ENV_CALLS_PER_MINUTE, CODE_DEFAULT_CALLS_PER_MINUTE),
        "callsPerDay": limit(ENV_CALLS_PER_DAY, CODE_DEFAULT_CALLS_PER_DAY),
    }


def effective_limits(control: dict[str, Any], settings: dict[str, Any] | None) -> dict[str, int | None]:
    """实际生效的限额：控制项里有就用控制项的，否则是 runtime 配置里的。"""
    configured = settings or {}
    return {
        "callsPerMinute": control.get("callsPerMinute") or configured.get("callsPerMinute"),
        "callsPerDay": control.get("callsPerDay") or configured.get("callsPerDay"),
    }


def allowed_principals(control: Any, resource_arn: str) -> list[str]:
    """``resource_arn`` 上的资源策略放行的主体；没有策略时是空列表。

    调用方角色被同名重建之后，这里读到的可能还是角色的 ARN，也可能是一串 ``AROA…`` 的内部 id。
    """
    try:
        raw = control.get_resource_policy(resourceArn=resource_arn).get("policy")
    except Exception as error:  # noqa: BLE001 - 只认"没有策略"这一种，其余照抛
        if getattr(error, "response", {}).get("Error", {}).get("Code") == "ResourceNotFoundException":
            return []
        raise
    document = json.loads(raw) if raw else {}
    principals: list[str] = []
    for statement in document.get("Statement", []):
        principal = statement.get("Principal")
        if statement.get("Effect") != "Allow" or not isinstance(principal, dict):
            continue
        listed = principal.get("AWS", [])
        principals += [listed] if isinstance(listed, str) else list(listed)
    return principals


def audit_field(name: str, value: str) -> tuple[str, str]:
    """审计行里 ``"名字": "值"`` 的两种写法（冒号后带不带空格）；匹配其一即可。"""
    return (f'"{name}": "{value}"', f'"{name}":"{value}"')


def audit_lines_with(
    logs: Any, log_group: str, since: datetime.datetime, tokens: list[str], fields: dict[str, str]
) -> list[str]:
    """同 ``audit_lines``，另外要求每个 ``fields`` 里的字段都等于给定的值。"""
    spellings = [audit_field(name, value) for name, value in fields.items()]
    return [
        line
        for line in audit_lines(logs, log_group, since, tokens)
        if all(any(spelling in line for spelling in pair) for pair in spellings)
    ]


def audit_lines(logs: Any, log_group: str, since: datetime.datetime, tokens: list[str]) -> list[str]:
    """专用 runtime 日志组里、``since`` 之后、同时含全部 ``tokens`` 的审计行。

    按子串匹配而不解析：不依赖平台怎样包装容器的日志行，COA 自己的指标过滤器也是按词匹配的。
    """
    start = int(since.timestamp() * 1000)
    arguments: dict[str, Any] = {"logGroupName": log_group, "startTime": start, "filterPattern": f'"{AUDIT_EVENT}"'}
    found: list[str] = []
    while True:
        response = logs.filter_log_events(**arguments)
        for event in response.get("events", []):
            message = str(event.get("message") or "")
            if AUDIT_EVENT in message and all(token in message for token in tokens):
                found.append(message)
        token = response.get("nextToken")
        if not token:
            return found
        arguments["nextToken"] = token
