"""桩替身：一个假的网关、一个假的 COA 专用服务、一个假的 Launchpad 控制台。不访问 AWS。

``World`` 是它们共享的状态。专用服务的行为照接口文档建模：先查固定命名空间和选项，再过开关和两个计数，
再查授权。标识全是编的（账号 000000000000）。
"""

from __future__ import annotations

import datetime
import io
import json
from typing import Any

import product_source
from coa_wiring import coa, steps
from coa_wiring.console import ConsoleClient
from coa_wiring.guard import LIST_TOOL, PUBLISHED_TOOLS, Identifiers
from coa_wiring.mcp import McpClient
from coa_wiring.report import Report

ACCOUNT = "000000000000"
REGION = "cn-northwest-1"
PRINCIPAL = "11111111-2222-4333-8444-555555555555"
NAMESPACE = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
OTHER_NAMESPACE = "99999999-8888-4777-8666-555555555555"
RUNTIME_ARN = f"arn:aws-cn:bedrock-agentcore:{REGION}:{ACCOUNT}:runtime/coa3_v3_mcp_svc_launchpad-AbCdEf1234"
GATEWAY_ID = "launchpad-gw-v3-abcdefghij"
GATEWAY_URL = f"https://{GATEWAY_ID}.gateway.bedrock-agentcore.{REGION}.amazonaws.com.cn/mcp"
CONSOLE_URL = "https://console.example.internal:8443"
PASSWORD = "not-a-real-password"  # noqa: S105 - 桩
WORKSPACE = "default"
# 最终用户身份：身份源里的一个合成账号，和控制台替它带给 COA 的那枚令牌（桩）。
ISSUER = "https://entry.example.internal:8443/idp/realms/platform"
USER_LOGIN = "smoke-analyst"
USER_SUB = "77777777-6666-4555-8444-333333333333"
USER_TOKEN = "header.claims-of-the-synthetic-user.signature"  # noqa: S105 - 桩

IDS = Identifiers(
    region=REGION,
    launchpad_env="v3",
    gateway_name="launchpad-gw-v3",
    target_name="coa",
    runtime_arn=RUNTIME_ARN,
    coa_prefix="coa3",
    coa_env="v3",
    identity_name="launchpad",
    principal=PRINCIPAL,
    namespace_id=NAMESPACE,
)

#: 每个工具声明的参数（够用来模拟"未声明的参数"）。
DECLARED = {
    "query": {"query", "namespaceId", "mode", "strategy", "timeoutMs", "maxResults"},
    "translate_sparql": {"query", "namespaceId"},
    "list_metrics": {"namespaceId", "maxResults", "nextToken"},
    "describe_schema": {"namespaceId", "maxResults", "includeProperties", "classFilter"},
    "rag_retrieval": {"query", "namespaceId", "topK", "minScore"},
    "graph_traversal": {"startUri", "namespaceId", "maxResults", "maxDepth"},
    LIST_TOOL: set(),
}
DATA = {
    "query": '{"answer": "Net Revenue is 188000"}',
    "translate_sparql": '{"sparql": "SELECT (COUNT(?o) AS ?n) WHERE { ?o a :Orders }"}',
    "list_metrics": '{"metrics": [{"name": "Net_Revenue"}]}',
    "describe_schema": '{"classes": [{"label": "customers"}]}',
    "rag_retrieval": '{"documents": [{"title": "late delivery incident"}]}',
    "graph_traversal": '{"entities": [{"label": "customers"}], "relationships": []}',
    LIST_TOOL: '{"dataDomains": [{"namespaceId": "%s", "name": "sales"}]}' % NAMESPACE,
}


def tool_definitions(target: str = "coa") -> list[dict[str, Any]]:
    return [
        {
            "name": f"{target}___{tool}",
            "description": f"COA {tool}",
            "inputSchema": {"type": "object", "properties": {name: {} for name in sorted(DECLARED[tool])}},
        }
        for tool in PUBLISHED_TOOLS
    ]


class Clock:
    def __init__(self, start: datetime.datetime | None = None) -> None:
        self.t = start or datetime.datetime(2026, 12, 1, 8, 0, 2, tzinfo=datetime.UTC)
        self.sleeps: list[float] = []

    def now(self) -> datetime.datetime:
        return self.t

    def monotonic(self) -> float:
        return self.t.timestamp()

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.advance(seconds)

    def advance(self, seconds: float) -> None:
        self.t += datetime.timedelta(seconds=seconds)


class World:
    """假环境的全部状态，以及对它做过的每一个改动（``changes``）。"""

    def __init__(self, clock: Clock | None = None) -> None:
        self.clock = clock or Clock()
        self.account = ACCOUNT
        self.gateways: list[dict[str, Any]] = [
            {
                "gatewayId": GATEWAY_ID,
                "name": "launchpad-gw-v3",
                "status": "READY",
                "roleArn": f"arn:aws-cn:iam::{ACCOUNT}:role/launchpad-gateway-role-{REGION}-v3",
                "gatewayUrl": GATEWAY_URL,
                "authorizerType": "AWS_IAM",
                "protocolConfiguration": {"mcp": {}},
            }
        ]
        self.targets: list[dict[str, Any]] = []
        self.runtime: dict[str, Any] = {
            "agentRuntimeArn": RUNTIME_ARN,
            "agentRuntimeVersion": "1",
            "status": "READY",
            "protocolConfiguration": {"serverProtocol": "MCP"},
            "environmentVariables": {
                coa.ENV_PRINCIPAL: PRINCIPAL,
                coa.ENV_RATE_TABLE: "coa3-v3-mcp-service-calls",
                coa.ENV_CALLS_PER_MINUTE: "300",
                coa.ENV_CALLS_PER_DAY: "50000",
            },
        }
        # COA 的资源策略和它的验证记录；网关角色
        role_arn = self.gateways[0]["roleArn"]
        self.role_created_at = self.clock.now() - datetime.timedelta(days=1)
        self.verified_caller_role: str | None = role_arn
        self.verified_at: int | None = int((self.clock.now() - datetime.timedelta(hours=1)).timestamp())
        self.policy_principals: dict[str, Any] = {RUNTIME_ARN: role_arn, RUNTIME_ARN + "/runtime-endpoint/DEFAULT": role_arn}
        self.changes: list[tuple[str, dict[str, Any]]] = []
        self.create_statuses = ["CREATING", "SYNCHRONIZING", "READY"]
        # COA 专用服务
        self.control_exists = True
        self.enabled = True
        # 开放的数据域：控制项里的 namespaces（None 是没有这一项）。pin_item 不是 None 时，控制项里那一项
        # 原样是它（用来放一个不是字符串集合的值）。
        self.pin: list[str] | None = [NAMESPACE]
        self.pin_item: Any = None
        self.pin_set_at: int | None = int((self.clock.now() - datetime.timedelta(hours=1)).timestamp())
        self.pin_set_by: str | None = "arn:aws-cn:sts::111122223333:assumed-role/Admin/earlier"
        self.honours_pin = True  # 假：runtime 不看控制项里的数据域，一直开放 unheeded_serves
        self.unheeded_serves = [NAMESPACE]
        self.pin_conflict_next = False  # 下一次写入之前，别人先把它改了
        self.limit_minute: int | None = None
        self.limit_day: int | None = None
        self.counters: dict[str, int] = {}
        # 服务主体在数据域里有没有授权。专用服务不看它：没带用户令牌的调用一律被拒。
        self.granted = False
        self.service_fallback = False  # 缺陷：没带令牌的调用按服务身份执行
        # 最终用户身份：这个用户有没有授权；以及三种“做错了”的专用服务和控制台，测试用来确认检查抓得住。
        self.user_granted = True
        self.downgrades_invalid_tokens = False  # 缺陷：无效令牌降为服务身份
        self.ignores_user_tokens = False  # 没升级的 COA：两个键被忽略
        self.console_sends_token = True  # 假：控制台没有带令牌，或者拦截器把两个键删了
        self.console_cut_next = 0  # 接下来几次“试调一个工具”控制台回 504
        # 合成账号登录的是哪个控制台、经哪个身份源（验收驱动的假环境换成它自己的地址）
        self.console_url, self.issuer = CONSOLE_URL, ISSUER
        self.refusal_names_ids = False  # 缺陷：拒绝的文字里带着主体和命名空间的标识
        #: 网关上挂着 Launchpad 的拦截器：没带主体令牌的数据调用被它先拒，到不了 COA；控制台自己的调用带着主体令牌
        self.interceptor_attached = False
        #: 假：网关说挂着，函数却不在请求路径上（直连的调用照样到了 COA）
        self.interceptor_in_path = True
        #: 拦截器的拒绝到调用方手里的形状：它自己答的是 JSON-RPC 错误；为真时是被压平成的工具结果（isError 加一段文字）
        self.interceptor_flattened = False
        #: 拦截器对直连调用说的原因（没带主体令牌：no_principal）；测试用来确认原因码不对时检查抓得住
        self.interceptor_why = "no_principal"
        #: 经控制台“试调一个工具”的账号这一次没有封进去的令牌，后端在主体令牌里说的原因（``None`` = 封进去了）。
        #: 只在挂着拦截器时有意义：拦截器照这个原因拒，控制台把它答成 gateway.data_identity_required。
        self.console_user_unsealed: str | None = None
        self.sign_ins: list[tuple[str, str, str]] = []
        self.audit: list[dict[str, Any]] = []
        self.call_seconds = 3.0
        self.cut_next = 0
        self.enable_fails = False
        self.switch_works = True
        self.limiter_works = True
        self.initializer_principal = PRINCIPAL
        #: 初始化函数的故障：（动作名，该动作的第几次调用，方式）。方式是 "after"（生效之后超时）、
        #: "before"（没生效就断开）或 "function_error"（函数自己报错）。
        self.lambda_faults: list[tuple[str, int, str]] = []
        self.mcp_requests: list[tuple[str, dict[str, Any]]] = []
        self.extra_tools: list[dict[str, Any]] = [{"name": "orders-api___list_orders", "description": "", "inputSchema": {}}]
        self.published_tools = tool_definitions()
        # Launchpad 控制台
        self.records: dict[str, dict[str, Any]] = {}
        self.import_status = "APPROVED"
        self.refresh_refusal: str | None = None  # 控制台拒绝更新这条记录时的 error_code
        self.console_password = PASSWORD
        self.console_platform_gateway = GATEWAY_ID  # 这个控制台自己的网关
        self.console_requests: list[tuple[str, str, dict[str, str], Any]] = []

    def served(self) -> list[str] | None:
        """runtime 实际开放的数据域；``None`` 是控制项里那一项读不懂。"""
        if not self.honours_pin:
            return list(self.unheeded_serves)  # 控制项里写什么都不看
        if self.pin_item is not None:
            return None
        return list(self.pin or [])

    # ---- 便利 ----

    def add_target(self, status: str = "READY", endpoint: str | None = None, target_id: str = "TARGET0001") -> dict[str, Any]:
        target = {
            "targetId": target_id,
            "name": "coa",
            "status": status,
            "statusReasons": None,
            "targetConfiguration": {"mcp": {"mcpServer": {"endpoint": endpoint or IDS.runtime_endpoint}}},
            "lastSynchronizedAt": self.clock.now(),
            "_pending": [],
        }
        self.targets.append(target)
        return target

    def mutations(self) -> list[str]:
        return [name for name, _ in self.changes]

    def tool_calls(self) -> list[tuple[str, dict[str, Any]]]:
        return [(params["name"], params["arguments"]) for method, params in self.mcp_requests if method == "tools/call"]

    # ---- COA 专用服务 ----

    def _count(self, key: str, limit: int) -> bool:
        if self.limiter_works and self.counters.get(key, 0) >= limit:
            return False
        self.counters[key] = self.counters.get(key, 0) + 1
        return True

    def _audit(
        self, tool: str, outcome: str, reason: str | None, identity: str | None = None, ref: Any = None, namespace: str | None = NAMESPACE
    ) -> None:
        ref = ref if isinstance(ref, dict) else {}
        line = {
            "event": coa.AUDIT_EVENT, "tool": tool, "outcome": outcome, "reason": reason, "principal": PRINCIPAL,
            "namespace": namespace,
            "identity": identity, "end_user": USER_SUB if identity == "user" else None,
            "caller_agent_id": ref.get("agentId"), "caller_session_id": ref.get("sessionId"), "caller_turn": ref.get("turn"),
            "no_user_reason": (ref.get("noUserReason") or "not_stated") if reason == coa.NO_USER_AUDIT_REASON else None,
        }
        self.audit.append({"timestamp": int(self.clock.now().timestamp() * 1000), "message": json.dumps(line)})

    def tool_call(self, tool: str, arguments: dict[str, Any], meta: Any = None, *, via_console: bool = False) -> tuple[str, bool]:
        """COA 的专用服务对一次到了它那里的调用怎么答。（挂着拦截器时，没带主体令牌的直连调用到不了这里：``transport``。）"""
        meta = meta if isinstance(meta, dict) and not self.ignores_user_tokens else {}
        ref = meta.get(coa.CALLER_REF_META_KEY)
        identity: str | None = None
        namespace = arguments.get("namespaceId")

        def refuse(reason: str, text: str) -> tuple[str, bool]:
            self._audit(tool, "refused", reason, identity, ref, namespace)
            return f"Error executing tool {tool}: {text}", True

        unknown = sorted(set(arguments) - DECLARED[tool])
        if unknown:
            return refuse("undeclared_argument", f"Unknown argument for {tool}: {unknown[0]}")
        # 顺序同 COA（接口文档 §3）：控制项（开关、开放的数据域）→ 请求的数据域 → 选项 → 计数。
        if self.switch_works and not (self.control_exists and self.enabled):
            return refuse("disabled", coa.NOT_ENABLED_TEXT)
        served = self.served()
        if served is None:
            return refuse("bad_namespace_pin", coa.NO_PIN_TEXT)
        if not served:
            return refuse("no_namespace_pin", coa.NO_PIN_TEXT)
        choose = False
        if tool == LIST_TOOL:
            pass  # 列出数据域的工具不带数据域参数：过了“有没有开放的”就往下走
        elif namespace is None:
            # 1.0.11 的专用服务只在带着数据域 ID 时读数据：没带的，验过身份之后回可选的清单（下面）。
            choose = True
        elif namespace not in served:
            return refuse("namespace_not_pinned", "This service endpoint does not serve the requested namespace")
        if tool == "query" and arguments.get("mode") not in (None, "standard"):
            return refuse("option_not_allowed", "mode is not available on this endpoint")
        if tool == "query" and arguments.get("timeoutMs", 0) > 30000:
            return refuse("option_not_allowed", "timeoutMs may not exceed 30000 on this endpoint")
        now = self.clock.now()
        if not self._count(now.strftime("MIN#%Y%m%d%H%M"), self.limit_minute or 300):
            return refuse("rate_minute", coa.RATE_MINUTE_TEXT)
        if not self._count(now.strftime("DAY#%Y%m%d"), self.limit_day or 50000):
            return refuse("rate_day", coa.RATE_DAY_TEXT)
        # 身份：在开关和计数之后（接口文档 3a）。带了令牌就验，验不过就拒；没带就拒（没有服务身份后备）。
        if coa.USER_TOKEN_META_KEY in meta:
            token = meta[coa.USER_TOKEN_META_KEY]
            problem = None
            if not isinstance(token, str) or not token:
                problem = ("user_token_malformed", "coa.identity.token_malformed: the user token is not a token")
            elif token != USER_TOKEN:
                problem = ("user_token_invalid", "coa.identity.token_invalid: the user token could not be verified")
            elif not isinstance(ref, dict) or ref.get("userSub") != USER_SUB:
                problem = ("caller_ref_mismatch", "coa.identity.caller_ref_mismatch: the call names another user than its token")
            if problem is None:
                identity = "user"
            elif not self.downgrades_invalid_tokens:
                return refuse(*problem)
        def choice(granted: bool) -> tuple[str, bool]:
            # 什么都不读，回这个调用方能查的开放数据域（不是错误），只能查一个时也一样。
            visible = [n for n in [NAMESPACE] if n in served] if granted else []
            self._audit(tool, "ok", "namespace_choice", identity, ref, None)
            return json.dumps({"namespaceRequired": True, "dataDomains": [{"namespaceId": n} for n in visible]}, indent=2), False

        if choose and identity == "user":
            return choice(self.user_granted)
        if identity == "user":
            # 这个用户的授权只在 NAMESPACE 上；别的数据域（包括不存在的）上他什么都没有
            if not self.user_granted or (namespace != NAMESPACE and tool != LIST_TOOL):
                return refuse("no_grant", "coa.identity.not_authorized: the user may not do this in this data domain")
        elif not self.service_fallback:
            return refuse(
                coa.NO_USER_AUDIT_REASON,
                "coa.identity.no_user: no data was read (reason: not_stated). The call did not carry the identity of the person it is made for."
                + (f" (User '{PRINCIPAL}' on namespace '{NAMESPACE}')" if self.refusal_names_ids else ""),
            )
        else:
            identity = "service"
            if choose:
                return choice(self.granted)
            # 授权是数据域所有者给的，只在 NAMESPACE 上；别的数据域上服务主体什么都没有。
            if not self.granted or (namespace != NAMESPACE and tool != LIST_TOOL):
                return refuse(
                    "no_grant",
                    "coa.identity.no_user: no user was named for this call, and the service identity may not do this here"
                    + (f" (User '{PRINCIPAL}' on namespace '{NAMESPACE}')" if self.refusal_names_ids else ""),
                )
        if tool == "list_metrics" and "nextToken" in arguments:
            self._audit(tool, "refused", "invalid_argument", identity, ref, namespace)
            return "Error executing tool list_metrics: Invalid nextToken", True
        self._audit(tool, "ok", None, identity, ref, namespace)
        return DATA[tool], False

    # ---- MCP 传输（网关） ----

    def transport(self, body: bytes, headers: Any) -> tuple[int, dict[str, str], str]:
        message = json.loads(body)
        method, params = message["method"], message.get("params") or {}
        self.mcp_requests.append((method, params))
        if method == "initialize":
            result: dict[str, Any] = {"protocolVersion": "2025-06-18", "capabilities": {}}
            return 200, {"mcp-session-id": "session-1"}, json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result})
        if method == "tools/list":
            ready = any(target["status"] == "READY" for target in self.targets)
            tools = self.extra_tools + (self.published_tools if ready else [])
            return 200, {}, "event: message\ndata: " + json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": {"tools": tools}})
        self.clock.advance(self.call_seconds)
        if self.cut_next:
            self.cut_next -= 1
            return 504, {}, "upstream timed out"
        if self.interceptor_attached and self.interceptor_in_path:
            # 拦截器的第 0 步：这个调用没带主体令牌（本工具直连的调用都没带），不发给 COA——不计数、没有审计行，
            # 调用方写在 _meta 里的两个键不看。答的是它自己的函数拼出来的 JSON-RPC 错误。
            error = product_source.interceptor_denial(self.interceptor_why)
            if self.interceptor_flattened:
                result = {"content": [{"type": "text", "text": "Tool execution failed: " + error["message"]}], "isError": True}
                return 200, {}, json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result})
            return 200, {}, json.dumps({"jsonrpc": "2.0", "id": message["id"], "error": error})
        text, is_error = self.tool_call(params["name"].split("___", 1)[1], params["arguments"], params.get("_meta"))
        result = {"content": [{"type": "text", "text": text}], "isError": is_error}
        return 200, {}, json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result})

    # ---- Launchpad 控制台 ----

    def console_http(
        self, method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float | None = None
    ) -> tuple[int, list[tuple[str, str]], str]:
        path = url.removeprefix(CONSOLE_URL)
        document = json.loads(body) if body else None
        self.console_requests.append((method, path, headers, document))
        if path == "/api/auth/login":
            if document != {"username": "local-admin", "password": self.console_password}:
                return 401, [], json.dumps({"code": "auth.invalid_credentials"})
            # 照真后端发：名字和路径取自 auth.py（Path=/api：发到 / 的请求不带它）
            name, path = product_source.session_cookie()
            return 200, [("Set-Cookie", f"{name}=signed-session; HttpOnly; Secure; Path={path}; SameSite=lax")], json.dumps({"ok": True})
        if headers.get("Cookie") != "launchpad_session=signed-session" or headers.get("X-Workspace") != WORKSPACE:
            return 401, [], json.dumps({"code": "auth.required"})
        if method == "GET" and path == "/api/registry/import-gateway/preview":
            gateways = [
                {"gateway_id": self.console_platform_gateway, "name": "platform", "platform": True, "targets": []},
                {"gateway_id": "another-gw-abcdefghij", "name": "another-gw", "platform": False, "targets": []},
            ]
            return 200, [], json.dumps({"gateways": gateways})
        if method == "POST" and path == "/api/registry/import-gateway":
            assert document is not None
            results = []
            for target in self.targets:
                if target["targetId"] not in document["target_ids"]:
                    continue
                record_id = "record-" + target["targetId"].lower()
                created = record_id not in self.records
                if created:  # 重复导入不改已有记录的内容
                    self.records[record_id] = {
                        "recordId": record_id,
                        "status": self.import_status,
                        "descriptors": {"mcp": {"tools": {"inlineContent": json.dumps({"tools": tool_definitions()})}}},
                    }
                    self.changes.append(("registry.import", {"record_id": record_id}))
                item = {
                    "name": target["name"], "target": target["name"], "target_id": target["targetId"],
                    "gateway_id": document["gateway_id"], "record_id": record_id, "created": created,
                    "reconciled": False, "status": self.records[record_id]["status"], "tool_source": "live",
                }
                # 带 refresh 的导入：已有记录与网关现在列出的不一致时改写它，记录还是那一条。
                # 字段同 launchpad/backend/app/services/registry_console.py 的 import_gateway_targets。
                if document.get("refresh") is True:
                    listed = json.dumps({"tools": self.published_tools})
                    tools = self.records[record_id]["descriptors"]["mcp"]["tools"]
                    item["refreshed"] = False
                    differs = json.loads(tools["inlineContent"]) != json.loads(listed)
                    # 读不到网关现在列出的工具时，一致不一致都判不了：不管记录是否已经一致，这一项都是失败项。
                    # 管理员否决或停用过的记录只在需要改写时才是失败项。
                    if not created and self.refresh_refusal == "registry.refresh_unavailable":
                        item.update(error_code=self.refresh_refusal, error="refused")
                    elif not created and differs:
                        if self.refresh_refusal:
                            item.update(error_code=self.refresh_refusal, error="refused")
                        else:
                            tools["inlineContent"] = listed
                            item["refreshed"] = True
                            self.changes.append(("registry.refresh", {"record_id": record_id}))
                results.append(item)
            out = {"gateway_id": document["gateway_id"], "gateway_name": "launchpad-gw-v3", "auth": "aws_iam",
                   "platform": True, "auto_approved": True, "live_error": None, "results": results}
            return 200, [], json.dumps(out)
        if method == "GET" and path.startswith("/api/registry/records/"):
            record = self.records.get(path.rsplit("/", 1)[-1])
            return (200, [], json.dumps(record)) if record else (404, [], json.dumps({"code": "registry.not_found"}))
        return 404, [], "{}"


class Control:
    """``bedrock-agentcore-control`` 的桩。"""

    def __init__(self, world: World) -> None:
        self.w = world

    def list_gateways(self, **kwargs: Any) -> dict[str, Any]:
        # 两页，验证翻页
        items = [{"gatewayId": g["gatewayId"], "name": g["name"], "status": g["status"]} for g in self.w.gateways]
        if "nextToken" not in kwargs and len(items) > 1:
            return {"items": items[:1], "nextToken": "page-2"}
        return {"items": items[1:] if kwargs.get("nextToken") else items}

    def get_gateway(self, gatewayIdentifier: str) -> dict[str, Any]:
        detail = dict(next(g for g in self.w.gateways if g["gatewayId"] == gatewayIdentifier))
        if self.w.interceptor_attached:
            detail["interceptorConfigurations"] = [{
                "interceptor": {"lambda": {"arn": "arn:aws-cn:lambda:cn-northwest-1:111122223333:function:launchpad-policy-interceptor-v3"}},
                "interceptionPoints": ["REQUEST", "RESPONSE"],
            }]
        return detail

    def get_resource_policy(self, resourceArn: str) -> dict[str, Any]:
        principal = self.w.policy_principals.get(resourceArn)
        if principal is None:
            error = Exception("no policy")
            error.response = {"Error": {"Code": "ResourceNotFoundException"}}  # type: ignore[attr-defined]
            raise error
        statements = [
            {"Sid": "AllowTheServiceCaller", "Effect": "Allow", "Principal": {"AWS": principal}, "Action": "bedrock-agentcore:InvokeAgentRuntime"},
            {"Sid": "DenyEveryoneElse", "Effect": "Deny", "Principal": "*", "Action": "bedrock-agentcore:InvokeAgentRuntime"},
        ]
        return {"policy": json.dumps({"Version": "2012-10-17", "Statement": statements})}

    def get_agent_runtime(self, agentRuntimeId: str) -> dict[str, Any]:
        assert agentRuntimeId == IDS.runtime_id
        return dict(self.w.runtime)

    def list_gateway_targets(self, gatewayIdentifier: str, **kwargs: Any) -> dict[str, Any]:
        return {"items": [{"targetId": t["targetId"], "name": t["name"], "status": t["status"]} for t in self.w.targets]}

    def get_gateway_target(self, gatewayIdentifier: str, targetId: str) -> dict[str, Any]:
        target = next(t for t in self.w.targets if t["targetId"] == targetId)
        if target["_pending"]:
            target["status"] = target["_pending"].pop(0)
            if target["status"] == "READY":
                target["lastSynchronizedAt"] = self.w.clock.now()
        return {key: value for key, value in target.items() if not key.startswith("_")}

    def create_gateway_target(self, **kwargs: Any) -> dict[str, Any]:
        self.w.changes.append(("create_gateway_target", kwargs))
        statuses = list(self.w.create_statuses)
        target = self.w.add_target(status=statuses[0], endpoint=kwargs["targetConfiguration"]["mcp"]["mcpServer"]["endpoint"])
        target["_pending"] = statuses[1:]
        return {"targetId": target["targetId"], "status": target["status"]}

    def synchronize_gateway_targets(self, gatewayIdentifier: str, targetIdList: list[str]) -> dict[str, Any]:
        self.w.changes.append(("synchronize_gateway_targets", {"gatewayIdentifier": gatewayIdentifier, "targetIdList": targetIdList}))
        target = next(t for t in self.w.targets if t["targetId"] == targetIdList[0])
        target["status"], target["_pending"] = "SYNCHRONIZING", ["SYNCHRONIZING", "READY"]
        return {"targets": []}

    def delete_gateway_target(self, gatewayIdentifier: str, targetId: str) -> dict[str, Any]:
        self.w.changes.append(("delete_gateway_target", {"gatewayIdentifier": gatewayIdentifier, "targetId": targetId}))
        self.w.targets = [t for t in self.w.targets if t["targetId"] != targetId]
        return {"status": "DELETING"}


class Sts:
    def __init__(self, world: World) -> None:
        self.w = world

    def get_caller_identity(self) -> dict[str, Any]:
        return {"Account": self.w.account, "Arn": f"arn:aws-cn:sts::{self.w.account}:assumed-role/operator/session"}


class Lambda:
    """COA 的初始化函数。"""

    def __init__(self, world: World) -> None:
        self.w = world

    def invoke(self, FunctionName: str, Payload: bytes) -> dict[str, Any]:
        assert FunctionName == "coa3-v3-idp-init", FunctionName
        event = json.loads(Payload)
        assert event["name"] == "launchpad"
        self.w.changes.append((event["action"], {k: v for k, v in event.items() if k not in ("action", "name")}))
        nth = sum(1 for name, _ in self.w.changes if name == event["action"])
        how = next((mode for action, which, mode in self.w.lambda_faults if (action, which) == (event["action"], nth)), None)
        if how == "after":
            self._apply(event)
            raise TimeoutError("Read timeout on endpoint URL")
        if how == "before":
            raise ConnectionError("Connection was closed before a response was received")
        if how == "function_error":
            error = {"errorMessage": "IDP_SERVICE_RATE_TABLE is not configured", "errorType": "ValueError"}
            return {"FunctionError": "Unhandled", "Payload": io.BytesIO(json.dumps(error).encode())}
        return self._apply(event)

    def _apply(self, event: dict[str, Any]) -> dict[str, Any]:
        base = {"name": "launchpad", "principal": self.w.initializer_principal}
        if event["action"] == "set-service-identity-limits":
            if "callsPerMinute" in event:
                self.w.limit_minute = event["callsPerMinute"]
            if "callsPerDay" in event:
                self.w.limit_day = event["callsPerDay"]
            out: dict[str, Any] = {**base, "limits": {k: v for k, v in event.items() if k.startswith("calls")}}
        elif event["action"] == "disable-service-identity":
            self.w.enabled = False
            out = {**base, "enabled": False, "control": "disabled"}
        elif event["action"] == "enable-service-identity":
            if self.w.enable_fails:
                error = {"errorMessage": "the resource policy has not been verified", "errorType": "ValueError"}
                return {"FunctionError": "Unhandled", "Payload": io.BytesIO(json.dumps(error).encode())}
            self.w.enabled = True
            out = {**base, "enabled": True, "control": "enabled"}
        elif event["action"] == "set-service-identity-namespaces":
            assert set(event) == {"action", "name", "namespaces", "expected", "by"}, sorted(event)
            if self.w.pin_conflict_next:
                self.w.pin_conflict_next, self.w.pin = False, ["somebody-elses-change"]
            current = sorted(self.w.pin or [])
            if self.w.pin_item is not None or sorted(event["expected"]) != current:
                found = "something that is not a set of namespace ids" if self.w.pin_item is not None else json.dumps(current)
                message = f"the namespaces of 'launchpad' are not what expected says: they are {found}. Nothing was changed"
                return {"FunctionError": "Unhandled", "Payload": io.BytesIO(json.dumps({"errorMessage": message}).encode())}
            self.w.pin = sorted(event["namespaces"]) or None
            self.w.pin_set_at, self.w.pin_set_by = int(self.w.clock.now().timestamp()), event["by"]
            out = {**base, "namespaces": sorted(event["namespaces"]), "previous": current, "by": event["by"], "at": self.w.pin_set_at}
        else:
            raise AssertionError(event)
        return {"Payload": io.BytesIO(json.dumps(out).encode())}


class DynamoDb:
    def __init__(self, world: World) -> None:
        self.w = world

    def get_item(self, TableName: str, Key: dict[str, Any], ConsistentRead: bool) -> dict[str, Any]:
        assert TableName == "coa3-v3-mcp-service-calls" and ConsistentRead
        assert Key["pk"] == {"S": f"SERVICE#{PRINCIPAL}"}
        sort_key = Key["sk"]["S"]
        if sort_key == "CONTROL":
            if not self.w.control_exists:
                return {}
            item: dict[str, Any] = {"enabled": {"BOOL": self.w.enabled}, "verifiedRuntimeArn": {"S": RUNTIME_ARN}}
            if self.w.verified_caller_role is not None:
                item["verifiedCallerRoleArn"] = {"S": self.w.verified_caller_role}
            if self.w.verified_at is not None:
                item["verifiedAt"] = {"N": str(self.w.verified_at)}
            if self.w.limit_minute is not None:
                item["callsPerMinute"] = {"N": str(self.w.limit_minute)}
            if self.w.limit_day is not None:
                item["callsPerDay"] = {"N": str(self.w.limit_day)}
            if self.w.pin_item is not None:
                item["namespaces"] = self.w.pin_item
            elif self.w.pin:
                item["namespaces"] = {"SS": list(self.w.pin)}
            if self.w.pin_set_at is not None:
                item["namespacesSetAt"] = {"N": str(self.w.pin_set_at)}
            if self.w.pin_set_by is not None:
                item["namespacesSetBy"] = {"S": self.w.pin_set_by}
            return {"Item": item}
        calls = self.w.counters.get(sort_key)
        return {"Item": {"calls": {"N": str(calls)}}} if calls is not None else {}


class Iam:
    def __init__(self, world: World) -> None:
        self.w = world

    def get_role(self, RoleName: str) -> dict[str, Any]:
        assert any(RoleName == str(g.get("roleArn") or "").rsplit("/", 1)[-1] for g in self.w.gateways), RoleName
        return {"Role": {"RoleName": RoleName, "CreateDate": self.w.role_created_at}}


class Logs:
    def __init__(self, world: World) -> None:
        self.w = world
        self.requests: list[dict[str, Any]] = []

    def filter_log_events(self, **kwargs: Any) -> dict[str, Any]:
        self.requests.append(kwargs)
        assert kwargs["logGroupName"] == "/aws/bedrock-agentcore/runtimes/coa3_v3_mcp_svc_launchpad-AbCdEf1234-DEFAULT"
        return {"events": [event for event in self.w.audit if event["timestamp"] >= kwargs["startTime"]]}


class Ssm:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []

    def get_parameter(self, **kwargs: Any) -> dict[str, Any]:
        self.requests.append(kwargs)
        return {"Parameter": {"Value": PASSWORD}}


class SignedInUser:
    """``coa_wiring.sso.SignedInUser`` 的桩：登录要对得上账号和密码；试调工具时由“控制台”带上这个用户的令牌。"""

    def __init__(self, world: World, base: str, workspace: str) -> None:
        assert (base, workspace) == (world.console_url, WORKSPACE), (base, workspace)
        self.w = world
        self.signed_in = False

    def sign_in(self, login: str, password: str, issuer: str) -> None:
        self.w.sign_ins.append((login, issuer, "password given" if password else "no password"))
        if (login, password, issuer) != (USER_LOGIN, PASSWORD, self.w.issuer):
            raise RuntimeError(f"账号 {login} 没有登录进控制台：idp-refused 用户名或密码不对")
        self.signed_in = True

    def call_tool(self, name: str, arguments: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        assert self.signed_in and timeout > 0
        self.w.clock.advance(self.w.call_seconds)
        if self.w.console_cut_next > 0:  # 控制台自己没有拿到结果（网关超时）
            self.w.console_cut_next -= 1
            self.w.mcp_requests.append(("console:tools/call", {"name": name, "arguments": arguments}))
            return {"http": 504, "isError": None, "text": "gateway.timeout"}
        if self.w.interceptor_attached and self.w.interceptor_in_path and self.w.console_user_unsealed:
            # 后端没有封进这个人的令牌（密封钥读不到、身份源连不上……）：拦截器拒，控制台按原因作答
            reason = self.w.console_user_unsealed
            passing = reason in ("token_unavailable", "seal_unavailable", "sealed_token_unreadable")
            self.w.mcp_requests.append(("console:tools/call", {"name": name, "arguments": arguments}))
            return {"http": 503 if passing else 403, "isError": None, "text": f"gateway.data_identity_required (reason: {reason})"}
        meta = None
        if self.w.console_sends_token:
            meta = {
                coa.USER_TOKEN_META_KEY: USER_TOKEN,
                coa.CALLER_REF_META_KEY: {"agentId": "hub", "sessionId": "console-try", "turn": "t-1", "userSub": USER_SUB},
            }
        self.w.mcp_requests.append(("console:tools/call", {"name": name, "arguments": arguments}))
        text, is_error = self.w.tool_call(name.split("___", 1)[1], arguments, meta, via_console=True)
        return {"http": 200, "isError": is_error, "text": text}


def make_deps(world: World) -> steps.Deps:
    return steps.Deps(
        control=Control(world),
        sts=Sts(world),
        lambda_=Lambda(world),
        dynamodb=DynamoDb(world),
        logs=Logs(world),
        ssm=Ssm(),
        iam=Iam(world),
        mcp=lambda url: McpClient(_bound(world, url), world.clock.monotonic),
        console=lambda base, ca_file, workspace: ConsoleClient(base, workspace, world.console_http),
        sso=lambda base, ca_file, workspace: SignedInUser(world, base, workspace),
        now=world.clock.now,
        monotonic=world.clock.monotonic,
        sleep=world.clock.sleep,
    )


def _bound(world: World, url: str) -> Any:
    assert any(url == g.get("gatewayUrl") for g in world.gateways), url
    return world.transport


# ---- 测试里常用的参数和断言辅助 ----------------------------------------------------------

#: 命令行上的全部环境标识（与 IDS 相同）。
BASE_ARGS = [
    "--region", REGION, "--launchpad-env", "v3", "--gateway-name", "launchpad-gw-v3", "--target-name", "coa",
    "--runtime-arn", RUNTIME_ARN, "--coa-prefix", "coa3", "--coa-env", "v3", "--identity-name", "launchpad",
]
PRINCIPAL_ARGS = ["--principal", PRINCIPAL, "--namespace-id", NAMESPACE]
AWS_ARGS = ["--ambient-credentials"]


def check(report: Report | dict[str, Any], check_id: str) -> dict[str, Any]:
    """结果里名为 ``check_id`` 的那一项检查（必须恰好一项）。"""
    document = report.as_dict() if isinstance(report, Report) else report
    found = [item for item in document["checks"] if item["id"] == check_id]
    assert len(found) == 1, f"{check_id}: {[item['id'] for item in document['checks']]}"
    return found[0]


def failed(report: Report | dict[str, Any]) -> list[str]:
    document = report.as_dict() if isinstance(report, Report) else report
    return [item["id"] for item in document["checks"] if not item["ok"]]
