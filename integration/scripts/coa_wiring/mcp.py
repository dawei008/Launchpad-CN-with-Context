"""经网关发 MCP 请求（JSON-RPC over streamable HTTP），用操作者自己的凭证做 SigV4 签名。

``McpClient`` 只管协议；怎么把一个请求发出去是 ``transport`` 的事。真实的传输是
``SigV4Transport``，单元测试里换成桩。
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Protocol

PROTOCOL_VERSION = "2025-06-18"
SESSION_HEADER = "Mcp-Session-Id"
_HEAD_CHARS = 300


class Transport(Protocol):
    """发一个 POST，返回（HTTP 状态，响应头，响应正文）。HTTP 错误状态不抛异常。"""

    def __call__(self, body: bytes, headers: Mapping[str, str]) -> tuple[int, Mapping[str, str], str]: ...


@dataclass
class CallResult:
    """一次 ``tools/call`` 的结果，够断言也够留档。"""

    tool: str
    arguments: dict[str, Any]
    http: int
    seconds: float
    is_error: bool | None
    text: str
    payload: dict[str, Any] = field(repr=False, default_factory=dict)

    @property
    def cut(self) -> bool:
        """没有拿到 MCP 结果：HTTP 不是 200，或者应答里没有 ``result``（超时、被切断、网关报错）。"""
        return self.http != 200 or "result" not in self.payload

    @property
    def succeeded(self) -> bool:
        return not self.cut and not self.is_error

    @property
    def refused(self) -> bool:
        """服务端作答了，答的是拒绝：HTTP 200 加 ``isError``。"""
        return not self.cut and bool(self.is_error)

    @property
    def body(self) -> str:
        """结果文字；没有结果时是错误对象，供留档。"""
        return self.text or json.dumps(self.payload.get("error") or self.payload, ensure_ascii=False)

    def row(self, label: str, **extra: Any) -> dict[str, Any]:
        return {
            "label": label,
            "tool": self.tool,
            "arguments": self.arguments,
            "http": self.http,
            "isError": self.is_error,
            "cut": self.cut,
            "seconds": self.seconds,
            "chars": len(self.text),
            "head": self.body[:_HEAD_CHARS],
            **extra,
        }


def _decode(raw: str) -> dict[str, Any]:
    """应答正文可能是 JSON，也可能是 SSE（``data:`` 行里是 JSON）。"""
    text = raw
    if raw.lstrip().startswith(("event:", "data:")) or "\ndata:" in raw[:400]:
        text = "\n".join(line[5:].strip() for line in raw.splitlines() if line.startswith("data:"))
    try:
        parsed = json.loads(text)
    except ValueError:
        return {"raw": raw[:800]}
    return parsed if isinstance(parsed, dict) else {"raw": raw[:800]}


class McpClient:
    """一个 MCP 会话。会话头由服务端给出时带上，没有就不带。"""

    def __init__(self, transport: Transport, monotonic: Callable[[], float] = time.monotonic) -> None:
        self._transport = transport
        self._monotonic = monotonic
        self._session: dict[str, str] = {}
        self._next_id = 0
        self.initialized = False

    @property
    def has_session(self) -> bool:
        return bool(self._session)

    def rpc(self, method: str, params: dict[str, Any] | None = None) -> tuple[int, dict[str, Any], float]:
        self._next_id += 1
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": self._next_id, "method": method}
        if params is not None:
            message["params"] = params
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **self._session,
        }
        started = self._monotonic()
        status, response_headers, raw = self._transport(json.dumps(message).encode(), headers)
        seconds = round(self._monotonic() - started, 2)
        session = next((v for k, v in response_headers.items() if k.lower() == SESSION_HEADER.lower()), None)
        if session:
            self._session[SESSION_HEADER] = session
        return status, _decode(raw), seconds

    def initialize(self) -> dict[str, Any]:
        status, payload, seconds = self.rpc(
            "initialize",
            {"protocolVersion": PROTOCOL_VERSION, "capabilities": {}, "clientInfo": {"name": "coa-wiring", "version": "1"}},
        )
        self.initialized = status == 200 and "result" in payload
        return {
            "http": status,
            "seconds": seconds,
            "protocolVersion": (payload.get("result") or {}).get("protocolVersion"),
            "session": self.has_session,
            "ok": self.initialized,
        }

    def list_tools(self) -> tuple[int, list[dict[str, Any]], dict[str, Any]]:
        """（HTTP 状态，工具清单，最后一份应答）。按 ``nextCursor`` 翻页直到取完。"""
        tools: list[dict[str, Any]] = []
        params: dict[str, Any] = {}
        while True:
            status, payload, _ = self.rpc("tools/list", params)
            result = payload.get("result") or {}
            tools += [tool for tool in result.get("tools", []) if isinstance(tool, dict)]
            cursor = result.get("nextCursor")
            if status != 200 or not cursor:
                return status, tools, payload
            params = {"cursor": cursor}

    def call_tool(self, name: str, arguments: dict[str, Any], meta: dict[str, Any] | None = None) -> CallResult:
        """``meta`` 是请求的 ``params._meta``（最终用户身份的两个键放在这里）；``None`` 就不带 ``_meta``。"""
        params: dict[str, Any] = {"name": name, "arguments": arguments}
        if meta is not None:
            params["_meta"] = meta
        status, payload, seconds = self.rpc("tools/call", params)
        result = payload.get("result")
        result = result if isinstance(result, dict) else {}
        text = " ".join(
            str(block.get("text", "")) for block in result.get("content", []) if isinstance(block, dict)
        ).strip()
        return CallResult(name, arguments, status, seconds, result.get("isError"), text, payload)


class SigV4Transport:
    """对网关地址发签名请求。凭证每次请求取一次，所以长时间运行时会跟着刷新。"""

    def __init__(
        self,
        url: str,
        region: str,
        credentials: Callable[[], Any],
        timeout: float,
        opener: Callable[..., Any] = urllib.request.urlopen,
    ) -> None:
        self._url = url
        self._region = region
        self._credentials = credentials
        self._timeout = timeout
        self._opener = opener

    def __call__(self, body: bytes, headers: Mapping[str, str]) -> tuple[int, Mapping[str, str], str]:
        from botocore.auth import SigV4Auth
        from botocore.awsrequest import AWSRequest

        request = AWSRequest(method="POST", url=self._url, data=body, headers=dict(headers))
        SigV4Auth(self._credentials(), "bedrock-agentcore", self._region).add_auth(request)
        outgoing = urllib.request.Request(self._url, data=body, headers=dict(request.headers), method="POST")
        try:
            with self._opener(outgoing, timeout=self._timeout) as response:
                return response.status, dict(response.headers.items()), response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as error:
            return error.code, dict(error.headers.items()), error.read().decode("utf-8", "replace")
        except OSError as error:  # 超时、连接被切断：记成"没有结果"，由调用方决定重试还是判失败
            return 0, {}, json.dumps({"error": {"transport": type(error).__name__, "message": str(error)[:200]}})
