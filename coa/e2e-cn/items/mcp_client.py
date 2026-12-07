#!/usr/bin/env python3
"""External MCP client for acceptance item 7. Independent of the web app and of the
product's own proxy: it speaks MCP streamable HTTP with the official `mcp` Python SDK.

It connects, initializes, lists the tools and calls the ones given. The bearer token is
read from the environment variable named by --token-env (never from an argument).

  E2E_MCP_TOKEN=<ID token> python3 items/mcp_client.py --url https://<ENTRY_IP>:8443/agentcore/mcp/ \
      --ca-file coa-entry-ca.pem --namespace-id <uuid> \
      --call list_metrics --call describe_schema --call 'query:What is the total amount of PAID orders?'

Prints one JSON document: server info, tool names, and for every call the arguments,
whether it is an error, and the returned text (truncated). Exit status 0 when the tool
list is non-empty and every requested call succeeded.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import ssl
import sys
import time

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client


def _verify(args):
    if args.insecure:
        return False
    if args.ca_file:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.load_verify_locations(cafile=args.ca_file)
        return ctx
    return True


def _args_for(tool: str, namespace_id: str, text: str | None) -> dict:
    if tool == "query":
        return {"query": text or "How many classes does the ontology have?", "namespaceId": namespace_id}
    if tool in ("translate_sparql", "rag_retrieval"):
        return {"query": text or "orders", "namespaceId": namespace_id}
    if tool == "graph_traversal":
        return {"startUri": text or "", "namespaceId": namespace_id}
    return {"namespaceId": namespace_id}


async def run(args, token: str) -> dict:
    verify = _verify(args)
    http_log: list[dict] = []

    async def on_response(resp: httpx.Response) -> None:
        http_log.append(
            {
                "method": resp.request.method,
                "status": resp.status_code,
                "content_type": resp.headers.get("content-type", ""),
                "has_mcp_session_id": "mcp-session-id" in resp.headers,
            }
        )

    def factory(headers=None, timeout=None, auth=None):
        return httpx.AsyncClient(
            headers=headers,
            timeout=timeout or httpx.Timeout(30, read=args.timeout),
            auth=auth,
            verify=verify,
            follow_redirects=True,
            event_hooks={"response": [on_response]},
        )

    out: dict = {"url": args.url, "tls": "insecure" if args.insecure else ("ca-file" if args.ca_file else "system")}
    headers = {"Authorization": f"Bearer {token}"}
    async with (
        streamablehttp_client(
            args.url, headers=headers, timeout=30, sse_read_timeout=args.timeout, httpx_client_factory=factory
        ) as (read, write, get_session_id),
        ClientSession(read, write) as session,
    ):
        init = await session.initialize()
        out["server"] = {"name": init.serverInfo.name, "version": init.serverInfo.version}
        out["protocol_version"] = init.protocolVersion
        out["mcp_session_id_received"] = bool(get_session_id())
        tools = await session.list_tools()
        out["tools"] = [
            {"name": t.name, "description": (t.description or "").strip().split("\n")[0]} for t in tools.tools
        ]
        out["calls"] = []
        for spec in args.call:
            tool, _, text = spec.partition(":")
            arguments = _args_for(tool, args.namespace_id, text or None)
            t0 = time.time()
            try:
                res = await session.call_tool(tool, arguments)
                body = "\n".join(getattr(c, "text", "") for c in res.content)
                out["calls"].append(
                    {
                        "tool": tool,
                        "arguments": arguments,
                        "is_error": bool(res.isError),
                        "seconds": round(time.time() - t0, 1),
                        "chars": len(body),
                        "text": body[: args.max_text] if args.max_text else body,
                    }
                )
            except Exception as e:  # the transcript must show what failed
                out["calls"].append(
                    {"tool": tool, "arguments": arguments, "is_error": True, "exception": f"{type(e).__name__}: {e}"}
                )
    out["http"] = http_log
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", required=True)
    ap.add_argument("--token-env", default="E2E_MCP_TOKEN")
    ap.add_argument("--namespace-id", required=True)
    ap.add_argument("--call", action="append", default=[], help="tool or tool:text; repeatable")
    ap.add_argument("--ca-file")
    ap.add_argument("--insecure", action="store_true", help="do not verify the server certificate")
    ap.add_argument("--timeout", type=float, default=300)
    ap.add_argument(
        "--max-text",
        type=int,
        default=4000,
        help="cut each returned text to this many characters in the output (0 = keep everything; "
        "the acceptance item uses 0 and judges the whole answer)",
    )
    args = ap.parse_args()
    token = os.environ.get(args.token_env)
    if not token:
        print(f"{args.token_env} is not set", file=sys.stderr)
        return 2
    try:
        out = asyncio.run(run(args, token))
    except BaseException as e:  # ExceptionGroup from the transport included
        inner = getattr(e, "exceptions", None)
        msg = "; ".join(f"{type(x).__name__}: {x}" for x in inner) if inner else f"{type(e).__name__}: {e}"
        print(json.dumps({"url": args.url, "error": msg.replace(token, "<TOKEN>")}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(out, ensure_ascii=False, indent=2))
    ok = bool(out.get("tools")) and all(not c["is_error"] for c in out.get("calls", []))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
