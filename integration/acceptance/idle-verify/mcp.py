#!/usr/bin/env python3
"""A query at the entry's MCP endpoint, sent again after the session has been idle: does it still get its answer?

    mcp.py <member tag> <seconds|k<seconds> ...>

One MCP session per waiting time, signed in as one of THIS ROUND'S members (iv.py accounts-create) with the
external MCP client's sign-in (authorization code with PKCE; the provider's form is filled by this process):

    initialize -> query (warm) -> wait -> the same query again

k<seconds> keeps the MCP runtime's side of the session busy during the wait (a tools/list every 60 seconds, which
does not reach the question service), so that only the question service's runtime session is idle. The question
service keeps one runtime session per caller and MCP session, so each session is idle for exactly its waiting
time whatever anybody else asks meanwhile. The namespace is the one opened to the members' group
(LPCOA_NAMESPACE_ID of the variable file). Writes mcp-<UTC>.json into IV_STATE_DIR; no token and no password.
"""
import asyncio
import json
import secrets
import ssl
import sys
import time
import urllib.parse

import httpx

import iv

REDIRECT = "http://localhost:9876/oauth/callback"  # the external MCP client's registered loopback address
QUESTION = iv.QUESTION
ACCEPT = "application/json, text/event-stream"


def utc() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def answer_of(response: httpx.Response) -> dict | None:
    """The JSON-RPC answer of a POST: the body, or the last data frame of an event stream."""
    if "text/event-stream" in response.headers.get("content-type", ""):
        frames = [line[5:].strip() for line in response.text.splitlines() if line.startswith("data:")]
        for frame in reversed(frames):
            try:
                return json.loads(frame)
            except ValueError:
                continue
        return None
    try:
        return response.json()
    except ValueError:
        return None


async def post(client: httpx.AsyncClient, url: str, headers: dict, body: dict) -> dict:
    began = time.time()
    record: dict = {"sent": utc(), "method": body.get("method")}
    try:
        response = await client.post(url, headers=headers, json=body)
    except Exception as error:  # noqa: BLE001 - what went wrong is the finding
        record.update(seconds=round(time.time() - began, 1), exception=f"{type(error).__name__}: {error}"[:300])
        return record
    record.update(
        seconds=round(time.time() - began, 1),
        status=response.status_code,
        content_type=response.headers.get("content-type", ""),
        request_id=response.headers.get("x-amzn-requestid"),
        session_header=response.headers.get("mcp-session-id"),
    )
    answer = answer_of(response)
    if answer is None:
        record["body"] = response.text[:300]
        return record
    if "error" in answer:
        record["rpc_error"] = json.dumps(answer["error"], ensure_ascii=False)[:400]
    result = answer.get("result") or {}
    if "content" in result:
        text = "\n".join(c.get("text", "") for c in result["content"] if isinstance(c, dict))
        record.update(is_error=bool(result.get("isError")), chars=len(text), text=text[:300])
    elif result:
        record["result_keys"] = sorted(result)
    return record


async def trial(client: httpx.AsyncClient, url: str, token: str, namespace: str, wait: int, keep: bool) -> dict:
    base = {"Authorization": f"Bearer {token}", "Accept": ACCEPT, "Content-Type": "application/json"}
    out: dict = {"wait_seconds": wait, "mcp_session_kept_busy": keep, "calls": []}
    init = await post(
        client,
        url,
        base,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "idle-probe", "version": "1"},
            },
        },
    )
    session = init.pop("session_header", None)
    out["initialize"] = init
    out["session"] = (session or "")[:8] + "…" if session else None
    if not session:
        out["stopped"] = "initialize gave no Mcp-Session-Id"
        return out
    headers = {**base, "Mcp-Session-Id": session}
    await post(client, url, headers, {"jsonrpc": "2.0", "method": "notifications/initialized"})
    call = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": "query", "arguments": {"query": QUESTION, "namespaceId": namespace}},
    }
    first = await post(client, url, headers, call)
    first.pop("session_header", None)
    out["calls"].append({"which": "warm", **first})
    if first.get("is_error") is not False:
        out["stopped"] = "the warm query did not answer"
        return out
    idle_from = time.time()
    if keep:
        pings = []
        while True:
            left = wait - (time.time() - idle_from)
            if left <= 25:  # the last touch of the MCP runtime is at least 25 s before the query
                await asyncio.sleep(max(0, left))
                break
            await asyncio.sleep(min(60, left - 25))
            ping = await post(client, url, headers, {"jsonrpc": "2.0", "id": 9, "method": "tools/list"})
            pings.append((ping.get("status"), bool(ping.get("result_keys")), ping.get("exception")))
        out["tools_list_calls_during_the_wait"] = len(pings)
        out["tools_list_not_answered"] = [p for p in pings if p[0] != 200 or not p[1]]
    else:
        await asyncio.sleep(wait)
    out["idle_seconds_before_the_second_query"] = round(time.time() - idle_from, 1)
    second = await post(client, url, headers, {**call, "id": 3})
    second.pop("session_header", None)
    out["calls"].append({"which": "after the wait", **second})
    out["answered_after_the_wait"] = second.get("is_error") is False
    return out


async def trials(url: str, verify, token: str, namespace: str, waits: list[tuple[int, bool]]) -> list[dict]:
    timeout = httpx.Timeout(30, read=300)
    async with httpx.AsyncClient(verify=verify, timeout=timeout) as client:
        return await asyncio.gather(*(trial(client, url, token, namespace, w, keep) for w, keep in waits))



def token_of(tag: str) -> str:
    row = iv.load()["accounts"][tag]
    agent = iv.Agent(iv.UrllibTransport(iv.CA_FILE))
    found = iv.idp.discovery(agent, iv.ISSUER)
    client_id = iv.session.client("ssm").get_parameter(Name=f"/{iv.V['SCL_PREFIX']}/mcp-client-id")["Parameter"]["Value"]
    verifier, challenge = iv.idp.pkce_pair()
    state = secrets.token_urlsafe(16)
    url = iv.idp.authorization_url(found["authorization_endpoint"], client_id, REDIRECT, state, challenge)
    walked = iv.idp.walk(agent, url, iv.idp.Account(row["login"], row["password"]), REDIRECT, issuer=iv.ISSUER)
    got = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(walked.location).query))
    if got.get("state") != state or "code" not in got:
        sys.exit(f"mcp.py: no authorization code: {got.get('error')}")
    answer = iv.idp.exchange(agent, found["token_endpoint"], client_id, got["code"], REDIRECT, verifier, origin=iv.V["LPCOA_ENTRY_ORIGIN"])
    document = answer.json()
    if answer.status != 200 or not isinstance(document, dict) or not (document.get("id_token") or document.get("access_token")):
        sys.exit(f"mcp.py: the token request was answered {answer.status}")
    return document.get("id_token") or document["access_token"]


def main() -> int:
    tag = sys.argv[1]
    waits = [(int(x.lstrip("k")), x.startswith("k")) for x in sys.argv[2:]]
    token = token_of(tag)
    verify = ssl.create_default_context(cafile=iv.CA_FILE)
    url = iv.V["LPCOA_ENTRY_ORIGIN"] + "/agentcore/mcp/"
    started = utc()
    results = asyncio.run(trials(url, verify, token, iv.V["LPCOA_NAMESPACE_ID"], waits))
    text = json.dumps({"started": started, "ended": utc(), "user": iv.login_of(tag), "trials": results}, indent=2, ensure_ascii=False)
    text = text.replace(token, "***").replace(iv.V["LPCOA_NAMESPACE_ID"], "<namespace>")
    out = iv.STATE_DIR / f"mcp-{started.replace(':', '').replace('-', '')}.json"
    out.write_text(text + "\n", encoding="utf-8")
    out.chmod(0o600)
    for row in results:
        calls = [(c["which"], c.get("status"), c.get("is_error"), c.get("seconds")) for c in row["calls"]]
        print(row["wait_seconds"], "kept busy" if row.get("mcp_session_kept_busy") else "both idle", row.get("stopped") or "", calls, flush=True)
    print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
