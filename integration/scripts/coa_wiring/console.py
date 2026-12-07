"""Launchpad 控制台的四个接口：登录、看导入预览、把网关目标导入工具目录、读一条目录记录。

- ``POST /api/auth/login``：``{username, password}``，会话在响应的 Cookie 里。
- ``GET /api/registry/import-gateway/preview``：只读。列出账号里的网关，这个控制台自己的那一个标 ``platform``。
- ``POST /api/registry/import-gateway``：``{gateway_id, target_ids, refresh}``；管理员导入平台网关的目标即批准。带
  ``refresh`` 时，已有记录与网关现在列出的不一致就改写它并重新批准，记录还是那一条，
  结果的每一项带 ``refreshed``。
- ``GET /api/registry/records/<id>``：工具清单在 ``descriptors.mcp.tools.inlineContent``（JSON 字符串）。

密码和会话 Cookie 不进任何输出。
"""

from __future__ import annotations

import http.cookies
import json
import ssl
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Protocol

WORKSPACE_HEADER = "X-Workspace"


class ConsoleError(Exception):
    """控制台没有按预期作答。消息里只有状态码和错误码，没有凭证。"""


class Http(Protocol):
    """发一个请求，返回（状态，响应头的列表，正文）。HTTP 错误状态不抛异常。"""

    def __call__(
        self, method: str, url: str, headers: dict[str, str], body: bytes | None
    ) -> tuple[int, list[tuple[str, str]], str]: ...


class UrllibHttp:
    """只信任给定的一份 CA 证书；没有"不校验证书"的选项。"""

    def __init__(self, ca_file: str, timeout: float, opener: Callable[..., Any] | None = None) -> None:
        self._timeout = timeout
        if opener is None:
            context = ssl.create_default_context(cafile=ca_file)
            opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=context)).open
        self._opener = opener

    def __call__(
        self, method: str, url: str, headers: dict[str, str], body: bytes | None
    ) -> tuple[int, list[tuple[str, str]], str]:
        request = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with self._opener(request, timeout=self._timeout) as response:
                return response.status, list(response.headers.items()), response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as error:
            return error.code, list(error.headers.items()), error.read().decode("utf-8", "replace")


def check_base_url(base_url: str) -> str:
    parsed = urllib.parse.urlsplit(base_url)
    if parsed.scheme != "https" or not parsed.netloc or parsed.path not in ("", "/") or parsed.query:
        raise ConsoleError("控制台地址必须是 https://<主机>[:端口]，不带路径")
    return f"https://{parsed.netloc}"


class ConsoleClient:
    def __init__(self, base_url: str, workspace: str, http: Http) -> None:
        self._base = check_base_url(base_url)
        self._workspace = workspace
        self._http = http
        self._cookie: str | None = None

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, list[tuple[str, str]], Any]:
        headers = {"Accept": "application/json", WORKSPACE_HEADER: self._workspace}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if self._cookie:
            headers["Cookie"] = self._cookie
        status, response_headers, raw = self._http(
            method, self._base + path, headers, json.dumps(body).encode() if body is not None else None
        )
        try:
            document = json.loads(raw) if raw else None
        except ValueError:
            document = None
        return status, response_headers, document

    @staticmethod
    def _error(what: str, status: int, document: Any) -> ConsoleError:
        code = document.get("code") if isinstance(document, dict) else None
        return ConsoleError(f"{what}: HTTP {status}" + (f" ({code})" if code else ""))

    def login(self, username: str, password: str) -> None:
        status, headers, document = self._request("POST", "/api/auth/login", {"username": username, "password": password})
        if status != 200:
            raise self._error("登录", status, document)
        jar = http.cookies.SimpleCookie()
        for name, value in headers:
            if name.lower() == "set-cookie":
                jar.load(value)
        if not jar:
            raise ConsoleError("登录: 响应里没有会话 Cookie")
        self._cookie = "; ".join(f"{name}={morsel.value}" for name, morsel in jar.items())

    def platform_gateway_ids(self) -> list[str]:
        """这个控制台自己的（平台）网关的 ID。只读。用来确认控制台属于哪套环境。"""
        status, _, document = self._request("GET", "/api/registry/import-gateway/preview")
        if status != 200 or not isinstance(document, dict) or not isinstance(document.get("gateways"), list):
            raise self._error("读导入预览", status, document)
        return [str(item.get("gateway_id")) for item in document["gateways"] if isinstance(item, dict) and item.get("platform") is True]

    def import_gateway(self, gateway_id: str, target_ids: list[str]) -> dict[str, Any]:
        """导入，并让已有的记录跟上网关现在列出的工具（``refresh``）。不删记录。"""
        status, _, document = self._request(
            "POST", "/api/registry/import-gateway", {"gateway_id": gateway_id, "target_ids": target_ids, "refresh": True}
        )
        if status != 200 or not isinstance(document, dict):
            raise self._error("导入网关目标", status, document)
        return document

    def record(self, record_id: str) -> dict[str, Any]:
        status, _, document = self._request("GET", f"/api/registry/records/{urllib.parse.quote(record_id, safe='')}")
        if status != 200 or not isinstance(document, dict):
            raise self._error("读目录记录", status, document)
        return document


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
