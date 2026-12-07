"""MCP 协议层和签名传输。"""

from __future__ import annotations

import io
import json
import urllib.error

from coa_wiring.mcp import SESSION_HEADER, McpClient, SigV4Transport


class Scripted:
    """按顺序回放应答，记下每个请求。"""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def __call__(self, body, headers):
        self.requests.append((json.loads(body), dict(headers)))
        return self.responses.pop(0)


def reply(result, status=200, headers=None, sse=False):
    text = json.dumps({"jsonrpc": "2.0", "id": 1, "result": result})
    return status, headers or {}, f"event: message\ndata: {text}\n\n" if sse else text


def test_initialize_keeps_the_session_header_for_later_requests():
    transport = Scripted(reply({"protocolVersion": "2025-06-18"}, headers={"mcp-session-id": "abc"}), reply({"tools": []}))
    client = McpClient(transport)
    opened = client.initialize()
    assert (opened["ok"], opened["http"], opened["session"], opened["protocolVersion"]) == (True, 200, True, "2025-06-18")
    assert client.initialized
    client.list_tools()
    assert SESSION_HEADER not in transport.requests[0][1]
    assert transport.requests[1][1][SESSION_HEADER] == "abc"
    assert [request["id"] for request, _ in transport.requests] == [1, 2]


def test_tools_list_reads_sse_and_follows_the_cursor():
    transport = Scripted(reply({"tools": [{"name": "a"}], "nextCursor": "c1"}, sse=True), reply({"tools": [{"name": "b"}]}))
    status, tools, _ = McpClient(transport).list_tools()
    assert status == 200 and [tool["name"] for tool in tools] == ["a", "b"]
    assert transport.requests[1][0]["params"] == {"cursor": "c1"}


def test_call_result_tells_success_refusal_and_cut_apart():
    ticks = iter([10.0, 12.5, 20.0, 20.4, 30.0, 31.0, 40.0, 41.0])
    transport = Scripted(
        reply({"content": [{"type": "text", "text": "data"}], "isError": False}),
        reply({"content": [{"type": "text", "text": "Error executing tool q: no"}], "isError": True}),
        (504, {}, "upstream timed out"),
        (200, {}, json.dumps({"jsonrpc": "2.0", "id": 4, "error": {"code": -32602, "message": "bad arguments"}})),
    )
    client = McpClient(transport, lambda: next(ticks))
    ok, refused, cut, rpc_error = (client.call_tool("coa___q", {"x": 1}) for _ in range(4))
    assert (ok.succeeded, ok.refused, ok.cut, ok.seconds, ok.text) == (True, False, False, 2.5, "data")
    assert (refused.succeeded, refused.refused, refused.cut) == (False, True, False)
    assert (cut.succeeded, cut.refused, cut.cut, cut.http) == (False, False, True, 504)
    assert (rpc_error.succeeded, rpc_error.refused, rpc_error.cut) == (False, False, True) and "bad arguments" in rpc_error.body
    assert transport.requests[0][0] == {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "coa___q", "arguments": {"x": 1}}}
    row = ok.row("label", attempt=1)
    assert row == {"label": "label", "tool": "coa___q", "arguments": {"x": 1}, "http": 200, "isError": False, "cut": False,
                   "seconds": 2.5, "chars": 4, "head": "data", "attempt": 1}


class Credentials:
    access_key, secret_key, token = "AKIDEXAMPLE", "not-a-real-secret", None  # noqa: S105 - 桩


class Response(io.BytesIO):
    status = 200
    headers = {"Mcp-Session-Id": "s"}

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


def test_sigv4_transport_signs_for_the_agentcore_service_and_region():
    seen = {}

    def opener(request, timeout):
        seen.update(url=request.full_url, headers={k.lower(): v for k, v in request.header_items()}, timeout=timeout, body=request.data)
        return Response(b'{"ok": true}')

    transport = SigV4Transport("https://gw.example.amazonaws.com.cn/mcp", "cn-northwest-1", Credentials, 42, opener)
    status, headers, text = transport(b"{}", {"Content-Type": "application/json"})
    assert (status, text, headers["Mcp-Session-Id"]) == (200, '{"ok": true}', "s")
    assert seen["url"] == "https://gw.example.amazonaws.com.cn/mcp" and seen["timeout"] == 42 and seen["body"] == b"{}"
    authorization = seen["headers"]["authorization"]
    assert authorization.startswith("AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/")
    assert "/cn-northwest-1/bedrock-agentcore/aws4_request" in authorization
    assert "not-a-real-secret" not in authorization


def test_sigv4_transport_returns_http_errors_and_network_failures_as_results():
    def http_error(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", {"x": "y"}, io.BytesIO(b'{"message": "denied"}'))

    def timed_out(request, timeout):
        raise TimeoutError("timed out")

    assert SigV4Transport("https://gw.example/mcp", "cn-northwest-1", Credentials, 1, http_error)(b"{}", {})[::2] == (403, '{"message": "denied"}')
    status, _, text = SigV4Transport("https://gw.example/mcp", "cn-northwest-1", Credentials, 1, timed_out)(b"{}", {})
    assert status == 0 and json.loads(text)["error"]["transport"] == "TimeoutError"
    result = McpClient(SigV4Transport("https://gw.example/mcp", "cn-northwest-1", Credentials, 1, timed_out)).call_tool("t", {})
    assert result.cut and not result.succeeded
