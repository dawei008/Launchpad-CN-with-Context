#!/usr/bin/env python3
"""A stand-in for what answers behind COA's entry, for the data-pages group of run.py.

The harness's "entry" nginx (TLS, the entry certificate) forwards `/api/`, `/agentcore/`,
`/questions/`, `/downloads/` and `/healthz` here unchanged. Every `/api/` and `/agentcore/`
request is admitted exactly as COA's entry admits a request that comes from the console
(launchpad/docs/cn/interfaces/deploy.md §11.0; coa/docs/cn/interfaces/entry.md) — COA's OWN
gate, `coa_entry.tokens.ConsoleGate`: RS256 and exact issuer with the signing keys read from
the local Keycloak, the audience `coa-console`, the authorized party `launchpad-web`, a
lifetime of at most 15 minutes, an e-mail, the console host's address as the connection's
peer, and the identity provider's own word that the token is still good (its userinfo
endpoint, asked as the entry asks it). One line per request goes to a log: the raw request
target as it arrived, the verdict and, when accepted, the claims that matter. Never the
token.

Three things behave as the contracts say (coa/docs/cn/interfaces/entry.md §14.2, §6;
coa/docs/cn/interfaces/query-trace-history.md):

* downloads go by one-time ticket: the API answers `{"downloadUrl": "/files/<ticket>"}`,
  and `GET /files/<ticket>` with the same user's token answers the file once (then 410;
  another user 403; no token 401), as an attachment that may never be shown as a page;
* an answer may stay silent for a long time before it streams: a question whose body
  carries `"silentSeconds": N` gets nothing for N seconds, then two pieces 2 s apart;
* a Playground question (`query` + `stream`) is answered with steps, the answer and its
  result, and is recorded as serve records a query: `listQueryTraces` (also `scopeOnly`)
  and `getQueryTrace` then answer from those records, per data domain. Everyone admitted
  here may read a whole domain (`scope: "namespace"`); the records live in this process.

Environment: COA_STUB_PORT, COA_STUB_ISSUER, COA_STUB_JWKS, COA_STUB_LOG, COA_STUB_CA.
PYTHONPATH must include coa/entry/src.
"""

import asyncio
import json
import os
import secrets
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from coa_entry.tokens import ConfirmationUnavailableError, ConsoleGate, TokenError, TokenVerifier

ISSUER = os.environ["COA_STUB_ISSUER"]
JWKS = os.environ["COA_STUB_JWKS"]
LOG = os.environ["COA_STUB_LOG"]
CA = os.environ["COA_STUB_CA"]
NOW = 1796000400  # a fixed instant for the canned rows
AUDIENCE = "coa-console"          # what the console's back end asks the provider for
AUTHORIZED_PARTY = "launchpad-web"  # ... as this client, and no other
# headers a client could write to pose as something upstream of the entry, and the
# console's own: none of them may arrive here
POSING = ("x-forwarded", "forwarded", "x-real-ip", "x-coa-", "x-apigw", "x-amz-security-token",
          "x-amz-date", "x-amz-content-sha256", "x-launchpad", "x-original")
# (X-Stub-Peer is this harness's own: its entry nginx writes the connection's peer there)

# the first is what a data page gets when its address names no data domain
NAMESPACES = [{"namespaceId": "ns-sales", "name": "sales", "displayName": "销售数据域",
               "status": "ACTIVE", "language": "zh-CN", "sourceCount": 1},
              {"namespaceId": "ns-supply", "name": "supply", "displayName": "供应链数据域",
               "status": "ACTIVE", "language": "zh-CN", "sourceCount": 0}]
BY_ID = {n["namespaceId"]: n for n in NAMESPACES}
SOURCES = [{"sourceId": "src-orders", "namespaceId": "ns-sales", "name": "订单库（Glue）",
            "status": "COMPLETED", "sourceType": "DATABASE", "sourceSubType": "GLUE_DATABASE",
            "createdAt": NOW, "updatedAt": NOW}]
QUESTIONS = {"questions": [{"label": "订单总额", "question": "上个月的订单总额是多少？"}]}
ONTOLOGY = b"@prefix ex: <http://example.org/sales#> .\nex:Order a ex:Class .\n"
TICKETS: dict[str, dict] = {}   # ticket -> {"sub": ..., "used": bool}
TICKETS_LOCK = threading.Lock()
TRACES: list[dict] = []         # the questions answered, oldest first (query-trace-history.md §3)
TRACES_LOCK = threading.Lock()
RETENTION_DAYS = 30
# What serve records of a question answered by SQL: Tier 1 misses, Tier 2 answers.
STEPS = [
    {"step": "t1.metric_match", "status": "miss", "durationMs": 0, "atMs": 4},
    {"step": "query.embed", "status": "success", "durationMs": 310, "atMs": 5},
    {"step": "t2.sql.generate", "status": "success", "durationMs": 1180, "atMs": 320},
    {"step": "t2.sql.authorize", "status": "allow", "durationMs": 12, "atMs": 1502},
    {"step": "t2.sql.firewall", "status": "success", "durationMs": 9, "atMs": 1515},
    {"step": "t2.sql.execute", "status": "success", "durationMs": 640, "atMs": 1525},
]
SQL = "SELECT status, COUNT(*) AS orders FROM orders GROUP BY status"


def _now() -> str:
    now = time.time()
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now)) + f".{int(now * 1000) % 1000:03d}Z"


def _refusal(error: str, status: int) -> dict:
    return {"error": error, "statusCode": status, "requestId": "stub"}


def answer_events(body: dict, claims: dict) -> list[dict]:
    """One Playground question: its steps, the answer in pieces, the result — and the record
    serve keeps of it, under the request id the answer carries."""
    request_id = str(body.get("requestId") or secrets.token_hex(8))
    namespace_id = str(body.get("namespace"))
    question = str(body.get("query"))
    domain = BY_ID.get(namespace_id, {}).get("displayName", namespace_id)
    answer = f"（替身）{domain}：三种状态，共 42 笔订单。"
    base = {"requestId": request_id, "timestamp": _now(), "sessionId": body.get("sessionId")}
    result = {
        "tier": 2, "confidence": {"score": 0.9, "rationale": "stand-in"},
        "synthesizedAnswer": answer, "queryUsed": SQL,
        "resultRows": [{"status": "PAID", "orders": 30}], "supportingContent": [],
        "trace": [{k: s[k] for k in ("step", "status", "durationMs")} for s in STEPS],
        "dataSources": [], "partial": False, "executionMode": "standard",
        "metadata": {"namespace": namespace_id, "modelId": "stand-in-model"},
    }
    with TRACES_LOCK:
        TRACES.append({
            "requestId": request_id, "namespaceId": namespace_id, "ts": _now(),
            "entry": "playground", "mode": "standard", "answeredBy": "tier2-sql", "status": "ok",
            "totalMs": 2165, "stepCount": len(STEPS), "truncated": False, "question": question,
            "principal": claims["sub"], "principalLabel": claims.get("email"),
            "sessionId": body.get("sessionId"), "answerPreview": answer,
        })
    events = [{**base, "type": "step", "payload": {"stepName": s["step"], **s}} for s in STEPS]
    events += [{**base, "type": "token", "payload": {"text": answer[i:i + 12]}}
               for i in range(0, len(answer), 12)]
    return [*events, {**base, "type": "done", "payload": {"result": result}}]


def trace_action(body: dict) -> dict:
    """`listQueryTraces` / `getQueryTrace`, one object each."""
    namespace_id = str(body.get("namespace"))
    if namespace_id not in BY_ID:
        return _refusal("NamespaceNotFoundError", 404)
    if body.get("action") == "listQueryTraces":
        if body.get("scopeOnly"):
            return {"scope": "namespace", "retentionDays": RETENTION_DAYS}
        with TRACES_LOCK:
            rows = [t for t in TRACES if t["namespaceId"] == namespace_id]
        wanted = str(body.get("questionContains") or "").lower()
        rows = [t for t in rows if wanted in t["question"].lower()]
        return {"items": rows[::-1][:int(body.get("limit") or 50)], "nextToken": None,
                "scope": "namespace", "scanned": len(rows), "retentionDays": RETENTION_DAYS}
    with TRACES_LOCK:
        found = [t for t in TRACES if t["namespaceId"] == namespace_id
                 and t["requestId"] == body.get("traceRequestId")
                 and body.get("ts") in (None, t["ts"])]
    if not found:
        return _refusal("QueryTraceNotFound", 404)
    return {"trace": {**found[-1], "steps": STEPS, "sql": SQL, "schemaVersion": 1},
            "withheld": [], "requestId": "stub", "statusCode": 200}


async def fetch_jwks():
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(JWKS, timeout=10) as response:
        return json.load(response)


USERINFO = os.environ["COA_STUB_USERINFO"]
ASKED_AS = {"Accept": "application/json", "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": os.environ["COA_STUB_PUBLIC_HOST"],
            "X-Forwarded-Port": os.environ["COA_STUB_PUBLIC_PORT"]}
CONSOLE_ADDRESSES = [a for a in os.environ["COA_STUB_CONSOLE_ADDRESSES"].split(",") if a]


async def confirm(token: str) -> bool:
    """The entry's own question (coa_entry/app.py): 200 = still good, 401 = no longer."""
    request = urllib.request.Request(
        USERINFO, headers={**ASKED_AS, "Authorization": f"Bearer {token}"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=5) as response:
            status = response.status
    except urllib.error.HTTPError as exc:
        status = exc.code
    except OSError as exc:
        raise ConfirmationUnavailableError(type(exc).__name__) from exc
    if status == 200:
        return True
    if status == 401:
        return False
    raise ConfirmationUnavailableError(f"HTTP {status}")


def admit(authorization: str | None, peer: str):
    # one gate per request: each runs in its own event loop (so nothing is remembered
    # between requests, and the provider is asked every time)
    gate = ConsoleGate(
        verifier=TokenVerifier(issuer=ISSUER, audiences=[AUDIENCE], fetch_jwks=fetch_jwks),
        audience=AUDIENCE, authorized_parties=[AUTHORIZED_PARTY], addresses=CONSOLE_ADDRESSES,
        confirm=confirm)
    return asyncio.run(gate.admit(authorization, peer))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def _send(self, status, body, content_type="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Coa-Entry-Request-Id", "stub")
        self.end_headers()
        self.wfile.write(data)

    def _record(self, **fields):
        row = {"at": round(time.time(), 3), "method": self.command, "target": self.path,
               "host": self.headers.get("Host"), "cookie": "Cookie" in self.headers, **fields}
        with open(LOG, "a") as log:
            log.write(json.dumps(row, ensure_ascii=False) + "\n")

    def _caller(self):
        try:
            claims = admit(self.headers.get("Authorization"), self.headers.get("X-Stub-Peer", ""))
        except TokenError as exc:
            self._record(accepted=False, reason=exc.reason)
            self._send(401, {"message": "Unauthorized"})
            return None
        except ConfirmationUnavailableError as exc:
            self._record(accepted=False, reason=f"confirmation unavailable: {exc}")
            self._send(503, {"message": "Service unavailable"})
            return None
        self._record(accepted=True, sub=claims["sub"], aud=claims["aud"], azp=claims.get("azp"),
                     email=claims.get("email"), typ=claims.get("typ"),
                     lifetime=claims["exp"] - claims["iat"],
                     posed=sorted(name for name in self.headers if name.lower().startswith(
                         POSING)))
        return claims

    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/healthz":
            return self._send(200, {"status": "ok"})
        if path == "/downloads/coa-entry-ca.pem":
            self._record(accepted=None)
            with open(CA, "rb") as ca:
                return self._send(200, ca.read(), "application/x-pem-file")
        if path.startswith("/questions/"):
            self._record(accepted=None)
            return self._send(200, QUESTIONS)
        if path.startswith("/files/"):
            return self._download(path.removeprefix("/files/"))
        if not path.startswith("/api/"):
            self._record(accepted=None)
            return self._send(404, {"message": "not an entry path"})
        claims = self._caller()
        if claims is None:
            return None
        if path == "/api/principals/me/grants":  # COA answers this one to every signed-in principal
            return self._send(200, {"grants": []})
        if path == "/api/namespaces":
            return self._send(200, {"namespaces": NAMESPACES})
        if path.removeprefix("/api/namespaces/") in BY_ID:
            found = BY_ID[path.removeprefix("/api/namespaces/")]
            return self._send(200, {"namespace": {**found, "canAccess": True}})
        if path == "/api/namespaces/ns-supply/sources":
            return self._send(200, {"items": []})
        if path == "/api/namespaces/ns-sales/sources":
            return self._send(200, {"items": SOURCES})
        if path == "/api/namespaces/ns-sales/ontologies/sales/download":
            ticket = "ontology." + secrets.token_urlsafe(24)
            with TICKETS_LOCK:
                TICKETS[ticket] = {"sub": claims["sub"], "used": False}
            return self._send(200, {"downloadUrl": f"/files/{ticket}"})
        return self._send(404, {"message": "no canned answer"})

    def _download(self, ticket: str):
        """`GET /files/<ticket>`: the user's token, one ticket, once."""
        claims = self._caller()
        if claims is None:
            return None
        with TICKETS_LOCK:
            known = TICKETS.get(ticket)
            if known is None or "?" in self.path:
                return self._send(404, {"message": "Not found"})
            if known["sub"] != claims["sub"]:
                return self._send(403, {"message": "Forbidden"})
            if known["used"]:
                return self._send(410, {"message": "Download link expired or already used"})
            known["used"] = True
        self.send_response(200)
        for name, value in (
            ("Content-Type", "application/octet-stream"),
            ("Content-Disposition", "attachment"),
            ("X-Content-Type-Options", "nosniff"),
            ("Content-Security-Policy", "sandbox; default-src 'none'"),
            ("Cache-Control", "no-store"),
            ("Content-Length", str(len(ONTOLOGY))),
        ):
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(ONTOLOGY)
        return None

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        path = self.path.split("?", 1)[0]
        if path.startswith("/files/"):
            self._record(accepted=None)
            return self._send(405, {"message": "Method not allowed"})
        if not path.startswith(("/api/", "/agentcore/")):
            self._record(accepted=None)
            return self._send(404, {"message": "not an entry path"})
        claims = self._caller()
        if claims is None:
            return None
        try:
            body = json.loads(raw or b"{}")
            silent = float(body.get("silentSeconds", 0))
        except (ValueError, AttributeError, TypeError):
            body, silent = {}, 0
        if path.startswith("/agentcore/") and silent > 0:
            return self._answer_after_silence(min(silent, 600))
        if path.startswith("/agentcore/") and body.get("action") in ("listQueryTraces",
                                                                    "getQueryTrace"):
            return self._frames([trace_action(body)])
        question = isinstance(body.get("query"), str) and body.get("stream")
        if path.startswith("/agentcore/") and question:
            return self._frames(answer_events(body, claims))
        return self._send(200, {"ok": True})

    def _frames(self, frames: list[dict]):
        """The runtime's answers are server-sent events, one object per frame."""
        text = "".join(f"data: {json.dumps(frame, ensure_ascii=False)}\n\n" for frame in frames)
        return self._send(200, text.encode(), "text/event-stream")

    def _answer_after_silence(self, seconds: float):
        """Headers at once, then nothing for `seconds`, then two events 2 s apart."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.flush()
        time.sleep(seconds)
        for index, text in enumerate(("静默之后的第一段", "第二段，回答结束")):
            if index:
                time.sleep(2)
            event = json.dumps({"type": "text", "text": text}, ensure_ascii=False)
            self.wfile.write(f"data: {event}\n\n".encode())
            self.wfile.flush()
        return None


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", int(os.environ["COA_STUB_PORT"])), Handler).serve_forever()
