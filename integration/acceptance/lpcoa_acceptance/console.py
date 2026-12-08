"""Launchpad 控制台的接口：登录、用户、本人的 /v1 访问凭证、模型提供方、Agent，以及控制台地址上给数据页面用的那几样。

接口的路径和字段照 ``launchpad/backend/app/routers/`` 写；``integration/tests/test_acceptance_contract.py``
核对这些字面在那边的源码里还找得到。密码、会话 Cookie、访问凭证不进任何输出。
"""

from __future__ import annotations

import json
import urllib.parse
from dataclasses import dataclass
from typing import Any

from . import idp
from .http import Agent, Cookie, HttpError, Response, without_query

SESSION_COOKIE = "launchpad_session"
OIDC_SESSION_COOKIE = "launchpad_oidc_session"
WORKSPACE_HEADER = "X-Workspace"
#: 本人的 /v1 访问凭证（launchpad/docs/cn/interfaces/api-access.md）：程序发起配对，人在控制台确认并在
#: 身份源重新输一次密码，程序凭设备码取走凭证，之后放在 ``Authorization: Bearer`` 里。
PAIRING_START_PATH = "/v1/auth/pairings"
PAIRING_TOKEN_PATH = "/v1/auth/pairings/token"  # noqa: S105 - 一条路径
CREDENTIALS_PATH = "/api/auth/api-credentials"
PAIRINGS_PATH = "/api/auth/pairings"
API_ACCESS_PAGE = "/v2/api-access"
V1_ME_PATH = "/v1/me"
V1_LOGOUT_PATH = "/v1/auth/logout"
INVALID_TOKEN = "auth.invalid_token"  # noqa: S105 - 一个错误码
#: 控制台在身份源里的登录客户端，和它的回调路径（产品常量，不随环境变）。
LOGIN_CLIENT = "launchpad-web"
OIDC_LOGIN_PATH = "/api/auth/oidc/login"
OIDC_CALLBACK_PATH = "/api/auth/oidc/callback"
APPLY_PATH = "/api/auth/oidc/apply"  # 登录页上"申请账户"去的地方：把人送到身份源的申请页
APPLICATIONS_PATH = "/api/users/applications"  # 管理员：等待批准的申请，通过、拒绝
APPLICATIONS_NOT_SUPPORTED = "applications.not_supported"
#: 数据页面（coa/docs/cn/interfaces/entry.md 第 14.7 节）：浏览器里没有任何 COA 的令牌，请求只带控制台的会话 Cookie，
#: 发到控制台地址；主机的 nginx 先问后端放不放，后端把这位用户的令牌加到转发的请求上。
DATA_REQUEST_HEADER = "X-Launchpad-Data"  # 页面发数据请求时带的标记头（非 GET 必须有）
DATA_AUTHORIZE_PATH = "/api/coa/authorize"  # 只供 nginx 的子请求；对外不存在
DIRECT_COA_PREFIX = "/coa/api"  # 浏览器自己带令牌调 COA 的转发前缀：控制台不提供，一律 404
SIGN_IN_FIRST = "auth.required"  # 没有会话、待批准、已停用、已到期、已登出
NO_IDENTITY = "data_pages.no_identity"  # 内置管理员：它没有身份源的账号
CROSS_SITE = "data_pages.cross_site"  # 不是从控制台页面发出的请求
#: 首次登录后等管理员批准、被停用、已过期：回调把浏览器送回 ``/?auth_error=<code>``。
PENDING = "auth.account_pending"
DISABLED = "auth.account_disabled"


class ConsoleError(Exception):
    """控制台没有按预期作答。消息里只有做的是什么、状态码和错误码。"""


def _fail(what: str, response: Response) -> ConsoleError:
    code = response.code
    return ConsoleError(f"{what}: HTTP {response.status}" + (f" ({code})" if code else ""))


@dataclass
class SsoResult:
    """一次经身份源的登录走到了哪。"""

    kind: str  # console | pending | refused（控制台拒绝）| idp-refused（身份源拒绝）
    code: str = ""  # 控制台拒绝时的错误码；身份源拒绝时是页面上的文字
    form_shown: bool = False
    password_changed: bool = False
    authorization: dict[str, str] | None = None  # 授权请求里可以公开的几项

    def brief(self) -> dict[str, Any]:
        return {"kind": self.kind, "code": self.code, "form_shown": self.form_shown, "password_changed": self.password_changed}


@dataclass
class Confirmation:
    """人在控制台确认一次配对（或自己取一枚凭证），走到了哪。"""

    kind: str  # confirmed | refused（控制台没有确认）| idp-refused（身份源拒绝了密码）| form-shown（要输密码而这一步不输）
    code: str = ""  # 没有确认时的错误码；身份源拒绝时是页面上的文字
    form_shown: bool = False  # 身份源有没有再问一次密码（必须问）
    prompt: str = ""  # 授权请求里的 prompt
    max_age: str = ""  # 授权请求里的 max_age

    def brief(self) -> dict[str, Any]:
        return {"kind": self.kind, "code": self.code, "form_shown": self.form_shown, "prompt": self.prompt, "max_age": self.max_age}


class Console:
    """一个会话（一只 Cookie 罐）眼里的控制台。"""

    def __init__(self, agent: Agent, base: str, workspace: str) -> None:
        self.agent = agent
        self.base = base.rstrip("/")
        self.workspace = workspace

    # ---- 基础 ----

    def call(self, method: str, path: str, body: Any = None, *, timeout: float = 60.0, headers: dict[str, str] | None = None) -> Response:
        sent = {"Accept": "application/json", WORKSPACE_HEADER: self.workspace, **(headers or {})}
        return self.agent.request(method, self.base + path, json_body=body, headers=sent, timeout=timeout)

    def status_of(self, path: str) -> int:
        return self.call("GET", path).status

    def ok(self, what: str, method: str, path: str, body: Any = None, *, expect: tuple[int, ...] = (200,), timeout: float = 60.0) -> Any:
        response = self.call(method, path, body, timeout=timeout)
        if response.status not in expect:
            raise _fail(what, response)
        return response.json()

    # ---- 登录 ----

    def auth_status(self) -> dict[str, Any]:
        document = self.ok("读登录状态", "GET", "/api/auth/status")
        if not isinstance(document, dict):
            raise ConsoleError("读登录状态: 应答不是 JSON 对象")
        return document

    def login_local(self, username: str, password: str) -> Response:
        """内置管理员的本地表单。状态码由调用方判定。"""
        return self.call("POST", "/api/auth/login", {"username": username, "password": password})

    def logout(self) -> dict[str, Any]:
        document = self.ok("登出", "POST", "/api/auth/logout")
        return document if isinstance(document, dict) else {}

    def session_cookie(self) -> Cookie | None:
        return self.agent.cookie(self.base, SESSION_COOKIE)

    def sso_begin(self, next_path: str = "/") -> tuple[str, dict[str, str]]:
        """点"统一登录"：控制台把浏览器送去哪。返回（授权地址，授权请求里可以公开的几项）。"""
        response = self.agent.get(f"{self.base}{OIDC_LOGIN_PATH}?next={urllib.parse.quote(next_path, safe='/')}")
        target = response.location
        if response.status != 302 or not target:
            raise _fail("发起统一登录", response)
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(target).query))
        public = ("response_type", "client_id", "redirect_uri", "scope", "code_challenge_method", "max_age")
        facts = {key: query[key] for key in public if key in query}
        facts["endpoint"] = without_query(target)
        facts["has_code_challenge"] = str(bool(query.get("code_challenge")))
        facts["has_client_secret"] = str("client_secret" in query)
        return target, facts

    def sso_sign_in(self, account: idp.Account, issuer: str, next_path: str = "/") -> SsoResult:
        """从控制台的登录按钮出发，在身份源登录，回到控制台。"""
        target, facts = self.sso_begin(next_path)
        callback = self.base + OIDC_CALLBACK_PATH
        try:
            walked = idp.walk(self.agent, target, account, callback, issuer=issuer)
        except idp.Refused as refusal:
            return SsoResult("idp-refused", refusal.said, form_shown=True, authorization=facts)
        answer = self.agent.get(walked.location)
        landed = answer.location or ""
        if answer.status != 302:
            raise _fail("统一登录的回调", answer)
        error = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(landed).query)).get("auth_error", "")
        common = {"form_shown": walked.form_shown, "password_changed": walked.password_changed, "authorization": facts}
        if error == PENDING:
            return SsoResult("pending", error, **common)
        if error:
            return SsoResult("refused", error, **common)
        return SsoResult("console", urllib.parse.urlsplit(landed).path, **common)

    # ---- 申请账户 ----

    def apply_begin(self) -> Response:
        """点登录页上的"申请账户"：控制台把浏览器送去哪（302 到身份源的申请页；不收申请时 404）。"""
        return self.agent.get(self.base + APPLY_PATH)

    def applications(self, *, offset: int = 0, q: str | None = None) -> Response:
        """管理员看等待批准的申请，一页（按登录名，一页最多 100 条）：``{"items", "total", "registration": {"open"}, …}``。"""
        query = urllib.parse.urlencode({"offset": offset, "limit": 100, **({"q": q} if q else {})})
        return self.call("GET", f"{APPLICATIONS_PATH}?{query}")

    def application_of(self, login: str) -> dict[str, Any] | None:
        document = self.applications(q=login).json()
        items = document.get("items") if isinstance(document, dict) else None
        return next((item for item in items or [] if item.get("username") == login), None)

    def approve_application(self, application_id: str, workspace: str) -> Response:
        """通过一条申请：不进身份源的任何组，只进这一个工作区。"""
        path = f"{APPLICATIONS_PATH}/{urllib.parse.quote(application_id, safe='')}/approve"
        return self.call("POST", path, {"groups": [], "workspace_ids": [workspace]})

    def reject_application(self, application_id: str) -> Response:
        return self.call("POST", f"{APPLICATIONS_PATH}/{urllib.parse.quote(application_id, safe='')}/reject", {})

    # ---- 用户（管理员） ----

    def find_user(self, email: str) -> dict[str, Any] | None:
        document = self.ok("查用户", "GET", f"/api/users?q={urllib.parse.quote(email)}&limit=50")
        items = document.get("items") if isinstance(document, dict) else None
        return next((u for u in items or [] if str(u.get("email", "")).lower() == email.lower()), None)

    def patch_user(self, user_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return self.ok("改用户", "PATCH", f"/api/users/{urllib.parse.quote(user_id, safe='')}", body)

    def delete_user(self, user_id: str) -> None:
        self.ok("删用户", "DELETE", f"/api/users/{urllib.parse.quote(user_id, safe='')}", expect=(200, 204))

    # ---- 本人的 /v1 访问凭证 ----

    def pairing_start(self, client_name: str, client_host: str | None = None) -> dict[str, Any]:
        """程序一侧：发起配对（不带会话）。应答里有设备码（只给程序）和用户码（给人看）。"""
        body: dict[str, Any] = {"client_name": client_name}
        if client_host:
            body["client_host"] = client_host
        response = self.agent.request("POST", self.base + PAIRING_START_PATH, json_body=body, headers={"Accept": "application/json"}, cookies=False)
        document = response.json()
        if response.status != 200 or not isinstance(document, dict) or not document.get("device_code"):
            raise _fail("发起配对", response)
        return document

    def pairing_collect(self, device_code: str) -> Response:
        """程序一侧：凭设备码取凭证。202 还没人确认；200 取到（只有一次）。状态码由调用方判定。"""
        return self.agent.request(
            "POST", self.base + PAIRING_TOKEN_PATH, json_body={"device_code": device_code}, headers={"Accept": "application/json"}, cookies=False
        )

    def pairing_show(self, user_code: str) -> Response:
        """人一侧：凭用户码看这次请求（程序自报的名字和机器、何时发起）。

        验收条目不用它；用它的是本机端到端的 ``launchpad/tests/e2e/oidc-local/api_access.py``。"""
        return self.call("GET", f"{PAIRINGS_PATH}/{urllib.parse.quote(user_code, safe='')}")

    def _reauthenticate(self, started: Response, account: idp.Account, issuer: str, *, password: bool = True) -> Confirmation:
        """确认的后一半：控制台给了去身份源的地址，在那里重新输一次密码，回到控制台。

        ``password=False``：不输密码——把地址里要求重新认证的两个参数（``prompt``、``max_age``）去掉再走，
        身份源就会拿浏览器里已有的会话直接答复。这两个参数经过浏览器，页面里的脚本或坐在浏览器前的人都去得掉；
        控制台必须认出这样的答复不是“当场重输了密码”。身份源照样出了表单（它那边没有会话）时停在表单上，不输。"""
        document = started.json()
        target = document.get("redirect") if isinstance(document, dict) else None
        if started.status != 200 or not target:
            return Confirmation("refused", started.code or f"http_{started.status}")
        parts = urllib.parse.urlsplit(target)
        query = dict(urllib.parse.parse_qsl(parts.query))
        asked = {"prompt": query.get("prompt", ""), "max_age": query.get("max_age", "")}
        if not password:
            kept = [(key, value) for key, value in urllib.parse.parse_qsl(parts.query) if key not in ("prompt", "max_age")]
            target = urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(kept)))
        try:
            walked = idp.walk(self.agent, target, account if password else None, self.base + OIDC_CALLBACK_PATH, issuer=issuer)
        except idp.FormShown:
            return Confirmation("form-shown", form_shown=True, **asked)
        except idp.Refused as refusal:
            return Confirmation("idp-refused", refusal.said, form_shown=True, **asked)
        answer = self.agent.get(walked.location)
        target_page = urllib.parse.urlsplit(answer.location or "")
        landed = dict(urllib.parse.parse_qsl(target_page.query))
        if answer.status != 302 or target_page.path != API_ACCESS_PAGE:
            return Confirmation("refused", landed.get("auth_error") or f"http_{answer.status}", form_shown=walked.form_shown, **asked)
        if landed.get("confirmed") == "1":
            return Confirmation("confirmed", form_shown=walked.form_shown, **asked)
        return Confirmation("refused", landed.get("error", ""), form_shown=walked.form_shown, **asked)

    def pairing_approve(self, user_code: str, account: idp.Account, issuer: str, *, password: bool = True) -> Confirmation:
        """人一侧：确认这次请求，并在身份源重新输一次密码（``password=False``：试着不输，见 ``_reauthenticate``）。"""
        started = self.call("POST", f"{PAIRINGS_PATH}/{urllib.parse.quote(user_code, safe='')}/approve", {"workspace_id": self.workspace})
        return self._reauthenticate(started, account, issuer, password=password)

    def pair(self, account: idp.Account, issuer: str, client_name: str = "lpcoa-acceptance") -> dict[str, Any]:
        """整条配对：程序发起，这个会话的人确认并重输密码，程序取走。返回取凭证的应答（含凭证）。"""
        opened = self.pairing_start(client_name)
        outcome = self.pairing_approve(str(opened["user_code"]), account, issuer)
        if outcome.kind != "confirmed" or not outcome.form_shown:
            raise ConsoleError(f"确认配对: {outcome.brief()}")
        collected = self.pairing_collect(str(opened["device_code"]))
        document = collected.json()
        if collected.status != 200 or not isinstance(document, dict) or not document.get("access_token"):
            raise _fail("取凭证", collected)
        return document

    def list_credentials(self, everyone: bool = False) -> list[dict[str, Any]]:
        document = self.ok("列访问凭证", "GET", CREDENTIALS_PATH + ("?everyone=true" if everyone else ""))
        return list(document.get("credentials") or []) if isinstance(document, dict) else []

    def revoke_credential(self, credential_id: str) -> int:
        return self.call("DELETE", f"{CREDENTIALS_PATH}/{urllib.parse.quote(credential_id, safe='')}").status

    def revoke_all_credentials(self) -> int:
        document = self.ok("作废全部访问凭证", "DELETE", CREDENTIALS_PATH)
        return int(document.get("deleted", 0)) if isinstance(document, dict) else 0

    def v1(self, method: str, path: str, credential: str, body: Any = None, *, timeout: float = 60.0) -> Response:
        """拿访问凭证调公开接口，不带会话。"""
        headers = {"Accept": "application/json", "Authorization": f"Bearer {credential}"}
        return self.agent.request(method, self.base + path, json_body=body, headers=headers, timeout=timeout, cookies=False)

    def v1_status(self, credential: str) -> int:
        """拿访问凭证调公开接口（列出可调的 Agent），不带会话。"""
        return self.v1("GET", "/v1/agents", credential).status

    # ---- 平台网关（确认控制台属于哪套环境） ----

    def platform_gateway_ids(self) -> list[str]:
        document = self.ok("读导入预览", "GET", "/api/registry/import-gateway/preview")
        gateways = document.get("gateways") if isinstance(document, dict) else None
        if not isinstance(gateways, list):
            raise ConsoleError("读导入预览: 应答里没有网关清单")
        return [str(g.get("gateway_id")) for g in gateways if isinstance(g, dict) and g.get("platform") is True]

    # ---- 模型提供方 ----

    def model_registry(self) -> dict[str, Any]:
        document = self.ok("读模型登记", "GET", "/api/settings/model-providers")
        if not isinstance(document, dict):
            raise ConsoleError("读模型登记: 应答不是 JSON 对象")
        return document

    def create_provider(self, body: dict[str, Any]) -> dict[str, Any]:
        return self.ok("登记模型提供方", "POST", "/api/settings/model-providers", body, expect=(201,))

    def register_credential(self, provider_id: str) -> dict[str, Any]:
        return self.ok("登记提供方的密钥", "POST", f"/api/settings/model-providers/{provider_id}/credential", timeout=120)

    def probe_provider(self, provider_id: str) -> dict[str, Any]:
        return self.ok("探测提供方", "POST", f"/api/settings/model-providers/{provider_id}/probe", timeout=120)

    def create_model(self, provider_id: str, api_model_name: str) -> Response:
        body = {"api_model_name": api_model_name, "kind": "chat", "probe": True}
        return self.call("POST", f"/api/settings/model-providers/{provider_id}/models", body, timeout=180)

    def probe_model(self, provider_id: str, model_ref: str) -> dict[str, Any]:
        path = f"/api/settings/model-providers/{provider_id}/models/{urllib.parse.quote(model_ref, safe='')}/probe"
        return self.ok("探测模型", "POST", path, {"apply": False}, timeout=180)

    # ---- Agent ----

    def create_agent(self, spec: dict[str, Any]) -> dict[str, Any]:
        return self.ok("建 Agent", "POST", "/api/agents", spec, expect=(202,))

    def agent_by_name(self, name: str) -> dict[str, Any] | None:
        document = self.ok("列 Agent", "GET", "/api/agents")
        agents = document.get("agents") if isinstance(document, dict) else None
        return next((a for a in agents or [] if a.get("name") == name), None)

    def get_agent(self, agent_id: str) -> Response:
        return self.call("GET", f"/api/agents/{agent_id}")

    def job(self, job_id: str) -> dict[str, Any]:
        return self.ok("读部署任务", "GET", f"/api/jobs/{job_id}")

    def invoke(self, agent_id: str, prompt: str, timeout: float, session_id: str | None = None) -> Response:
        body = {"prompt": prompt, **({"session_id": session_id} if session_id else {})}
        return self.call("POST", f"/api/agents/{agent_id}/invoke", body, timeout=timeout)

    def call_tool(self, name: str, arguments: dict[str, Any], timeout: float = 120.0) -> Response:
        """控制台的"试调一个工具"：后端经这个工作区的网关调它；COA 的工具带上当前登录的人的令牌（没有就不带）。"""
        return self.call("POST", "/api/tools/call", {"name": name, "arguments": arguments}, timeout=timeout)

    def chat(self, agent_id: str, prompt: str, timeout: float, session_id: str | None = None) -> tuple[int, str, str]:
        """对话页的一轮（``POST /api/chat/<agent>``，应答是事件流）：（状态码，回答的文字，对话号）。

        成员在对话页用的就是这条路；同步的 ``/invoke`` 也记对话，但没有事件流。流里出了 ``error`` 事件时，
        文字是那条错误。
        """
        body = {"prompt": prompt, **({"session_id": session_id} if session_id else {})}
        answer = self.call("POST", f"/api/chat/{agent_id}", body, timeout=timeout, headers={"Accept": "text/event-stream"})
        text, opened, event = [], "", ""
        for line in answer.text.splitlines():
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:") and event in ("meta", "delta", "error"):
                try:
                    data = json.loads(line[5:])
                except ValueError:
                    continue
                if event == "meta":
                    opened = str(data.get("session_id") or "")
                elif event == "delta":
                    text.append(str(data.get("text") or ""))
                else:
                    text = [f"[error] {data.get('message')}"]
        return answer.status, "".join(text), opened

    def sessions(self, agent_id: str) -> list[str]:
        """这个会话的人在这个 Agent 上看得到的对话的编号。"""
        document = self.ok("列对话", "GET", f"/api/chat/{agent_id}/sessions")
        return [str(row.get("session_id")) for row in (document.get("sessions") or [])] if isinstance(document, dict) else []

    def history(self, agent_id: str, session_id: str) -> Response:
        return self.call("GET", f"/api/chat/{agent_id}/history?session_id={urllib.parse.quote(session_id, safe='')}")

    def trace(self, session_id: str) -> Response:
        return self.call("GET", f"/api/traces/{urllib.parse.quote(session_id, safe='')}", timeout=120)

    def observability(self, path: str) -> Response:
        """可观测页的一个读接口（``/api/observability/…``）；它们查日志，慢。"""
        return self.call("GET", "/api/observability" + path, timeout=120)

    def workspace_visibility(self) -> str | None:
        """这个工作区里成员彼此看不看得到对方建的东西：``shared`` 或 ``isolated``；读不到返回 ``None``。"""
        document = self.call("GET", f"/api/workspaces/{urllib.parse.quote(self.workspace, safe='')}/settings/visibility").json()
        return str(document.get("resource_visibility")) if isinstance(document, dict) and document.get("resource_visibility") else None

    def delete_agent(self, agent_id: str, timeout: float = 600.0) -> int:
        """删一个 Agent。控制台连同它的 runtime 一起删完才作答（会超过两分钟）；等不到应答返回 0。"""
        try:
            return self.call("DELETE", f"/api/agents/{agent_id}", timeout=timeout).status
        except HttpError:
            return 0

    def gateway_tool(self, name: str) -> dict[str, Any] | None:
        """规格里指向一个网关目标的工具引用，照控制台建 Agent 的向导那样拼：取注册中心里可挂载的那条记录，
        带上记录号和这个工作区的网关号（不带网关号的引用后端拒绝：422 agent.gateway_tool_unbound）。没有这样的记录返回 ``None``。"""
        document = self.ok("读可挂载的记录", "GET", "/api/registry/attachables?refresh=true", timeout=120)
        rows = document.get("mcp_servers") if isinstance(document, dict) else None
        row = next((r for r in rows or [] if r.get("name") == name and r.get("gateway") is True), None)
        if row is None or not row.get("record_id") or not row.get("gateway_id") or row.get("attachable") is False:
            return None
        return {"type": "gateway", "name": name, "config": {"record_id": row["record_id"], "gateway_id": row["gateway_id"]}}

    # ---- 控制台地址上给数据页面用的 ----

    def page(self, path: str) -> Response:
        """按地址打开一个页面（单页应用：服务器给的是同一份入口文档）。"""
        return self.agent.request("GET", self.base + path, headers={"Accept": "text/html"}, cookies=False)

    def runtime_config(self) -> Response:
        return self.agent.request("GET", self.base + "/runtime-config.json", headers={"Accept": "application/json"}, cookies=False)

    def data_endpoint(self) -> str:
        """数据页面的请求要去的前缀：运行时配置里的 ``apiEndpoint``。它是不是本地址上的路径由 28 项判定；
        这里的请求不论它写的是什么都只发到控制台地址（``data_api`` 把它接在控制台地址后面）。"""
        config = self.runtime_config().json()
        api = config.get("apiEndpoint") if isinstance(config, dict) else None
        if not isinstance(api, str) or not api:
            raise ConsoleError("控制台地址上没有运行时配置，或者里面没有 apiEndpoint")
        return api

    def data_api(self, api_base: str, path: str, *, headers: dict[str, str] | None = None, marked: bool = True,
                 method: str = "GET", cookies: bool = True) -> Response:
        """数据页面调 COA 接口的方式：发到控制台地址，只带控制台的会话 Cookie 和标记头。

        令牌由控制台后端加到转发的请求上，浏览器（和这里）拿不到。``cookies=False`` 是不带会话的访客。
        """
        url = self.base + api_base.rstrip("/") + path
        sent = {"Accept": "application/json", **({DATA_REQUEST_HEADER: "1"} if marked else {}), **(headers or {})}
        return self.agent.request(method, url, headers=sent, json_body={} if method not in ("GET", "HEAD") else None, cookies=cookies)
