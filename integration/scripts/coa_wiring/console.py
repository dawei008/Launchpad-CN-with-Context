"""Launchpad 控制台的四个接口：登录、看导入预览、把网关目标导入工具目录、读一条目录记录。

- ``POST /api/auth/login``：``{username, password}``，会话在响应的 Cookie 里。
- ``GET /api/registry/import-gateway/preview``：只读。列出账号里的网关，这个控制台自己的那一个标 ``platform``。
- ``POST /api/registry/import-gateway``：``{gateway_id, target_ids, refresh}``；管理员导入平台网关的目标即批准。带
  ``refresh`` 时，已有记录与网关现在列出的不一致就改写它并重新批准，记录还是那一条，
  结果的每一项带 ``refreshed``。
- ``GET /api/registry/records/<id>``：工具清单在 ``descriptors.mcp.tools.inlineContent``（JSON 字符串）。

请求、Cookie、只信任给定的那一份 CA，用的是验收驱动（``integration/acceptance/lpcoa_acceptance``）的那一套。
密码和会话 Cookie 不进任何输出。
"""

from __future__ import annotations

import json
import urllib.parse
from typing import Any, Callable

#: ``(方法, 地址, 请求头, 正文, 超时) -> (状态, 响应头的列表, 正文)``，HTTP 错误状态不抛异常（验收驱动的 ``http.Transport``）。
Transport = Callable[[str, str, dict[str, str], bytes | None, float], tuple[int, list[tuple[str, str]], str]]


class ConsoleError(Exception):
    """控制台没有按预期作答。消息里只有状态码和错误码，没有凭证。"""


def check_base_url(base_url: str) -> str:
    parsed = urllib.parse.urlsplit(base_url)
    if parsed.scheme != "https" or not parsed.netloc or parsed.path not in ("", "/") or parsed.query:
        raise ConsoleError("控制台地址必须是 https://<主机>[:端口]，不带路径")
    return f"https://{parsed.netloc}"


class ConsoleClient:
    """一个会话。请求和 Cookie 交给验收驱动的控制台客户端（``sso`` 把它带进来；只有调控制台的这一步才导入它）。"""

    def __init__(self, base_url: str, workspace: str, transport: Transport) -> None:
        from .sso import Agent, Console

        self._console = Console(Agent(transport, user_agent="coa-wiring"), check_base_url(base_url), workspace)

    @staticmethod
    def _error(what: str, status: int, document: Any) -> ConsoleError:
        code = document.get("code") if isinstance(document, dict) else None
        return ConsoleError(f"{what}: HTTP {status}" + (f" ({code})" if code else ""))

    def _object(self, what: str, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        response = self._console.call(method, path, body)
        document = response.json()
        if response.status != 200 or not isinstance(document, dict):
            raise self._error(what, response.status, document)
        return document

    def login(self, username: str, password: str) -> None:
        response = self._console.login_local(username, password)
        if response.status != 200:
            raise self._error("登录", response.status, response.json())
        # 按名字找，不按“发到 / 的请求带哪些”：后端的会话 Cookie 是 Path=/api，发到 / 的请求不带它（验收驱动也这样取）
        if self._console.session_cookie() is None:
            raise ConsoleError("登录: 响应里没有会话 Cookie")

    def platform_gateway_ids(self) -> list[str]:
        """这个控制台自己的（平台）网关的 ID。只读。用来确认控制台属于哪套环境。"""
        document = self._object("读导入预览", "GET", "/api/registry/import-gateway/preview")
        if not isinstance(document.get("gateways"), list):
            raise self._error("读导入预览", 200, document)
        return [str(item.get("gateway_id")) for item in document["gateways"] if isinstance(item, dict) and item.get("platform") is True]

    def import_gateway(self, gateway_id: str, target_ids: list[str]) -> dict[str, Any]:
        """导入，并让已有的记录跟上网关现在列出的工具（``refresh``）。不删记录。"""
        body = {"gateway_id": gateway_id, "target_ids": target_ids, "refresh": True}
        return self._object("导入网关目标", "POST", "/api/registry/import-gateway", body)

    def record(self, record_id: str) -> dict[str, Any]:
        return self._object("读目录记录", "GET", f"/api/registry/records/{urllib.parse.quote(record_id, safe='')}")


def record_tools(record: dict[str, Any]) -> list[dict[str, Any]] | None:
    """目录记录里登记的工具定义；记录里没有工具清单时是 ``None``。"""
    tools = ((record.get("descriptors") or {}).get("mcp") or {}).get("tools") or {}
    inline = tools.get("inlineContent")
    if not isinstance(inline, str):
        return None
    try:
        listed = json.loads(inline).get("tools")
    except (ValueError, AttributeError):
        return None
    return listed if isinstance(listed, list) else None
