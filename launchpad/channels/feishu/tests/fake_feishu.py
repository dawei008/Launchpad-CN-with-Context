#!/usr/bin/env python3
"""A stand-in for the Feishu open platform, on loopback: for this package's tests and for
the local walk (`launchpad/tests/e2e/oidc-local/feishu_bot.py`).

It speaks what the official Python SDK (`lark-oapi`, `lark_oapi/ws/client.py`) expects of
the real platform, so the channel process under test is the real SDK client with its
`domain` pointed here:

    POST /callback/ws/endpoint                         app id + app secret -> a ws address
    ws   /ws?device_id=&service_id=                    pbbp2 frames: events out, acks in
    POST /open-apis/auth/v3/tenant_access_token/internal
    POST /open-apis/im/v1/messages?receive_id_type=    the bot sends a message
    POST /open-apis/im/v1/messages/{message_id}/reply  the bot replies

What it keeps of the platform's documented behaviour (links in the design note):

* an event goes to ONE connected client, picked at random ("集群模式，不支持广播");
* the client must answer within 3 seconds, otherwise the event is pushed again — here
  after `--retry` seconds (the platform: 15 s, 5 min, 1 h, 6 h), at most 4 times;
* a re-push carries the same event and message ids;
* a message sent with a `uuid` is sent once: the same `uuid` again answers the first
  message's id and adds nothing.

What it does not model: permissions and scopes, rate limits, cards, anything but text.

The walk drives it through `/_test/…` (loopback only, not part of Feishu):

    POST /_test/send     {open_id, text, chat_type?, chat_id?, tenant_key?, sender_tenant_key?,
                          app_id?, sender_type?, message_type?, age_seconds?}
                         -> {message_id, acked, …}
    GET  /_test/outbox   every message the bot sent, in order
    GET  /_test/stats    connections, pushes, acks, re-pushes
    POST /_test/drop     close every long connection (the SDK reconnects)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

import websockets
from lark_oapi.ws.pb.pbbp2_pb2 import Frame

ACK_SECONDS = 3.0
MAX_REPUSH = 4


class Platform:
    def __init__(self, app_id: str, app_secret: str, retry: float) -> None:
        self.app_id, self.app_secret, self.retry = app_id, app_secret, retry
        self.loop: asyncio.AbstractEventLoop | None = None
        self.connections: dict[str, Any] = {}
        self.waiting: dict[str, asyncio.Future] = {}
        self.tenant_tokens: set[str] = set()
        self.sent_uuids: dict[str, str] = {}
        self.outbox: list[dict[str, Any]] = []
        self.messages: dict[str, dict[str, Any]] = {}  # message_id -> {chat_id, open_id}
        self.stats = {"pushes": 0, "acks": 0, "repushes": 0, "refused_secrets": 0,
                      "connected_total": 0, "late_acks": 0}
        self.lock = threading.Lock()

    # ── the long connection ──────────────────────────────────────────────────────

    async def serve_ws(self, ws: Any) -> None:
        query = parse_qs(urlsplit(ws.request.path).query)
        device = (query.get("device_id") or [""])[0]
        self.connections[device] = ws
        self.stats["connected_total"] += 1
        try:
            async for raw in ws:
                frame = Frame()
                frame.ParseFromString(raw)
                headers = {h.key: h.value for h in frame.headers}
                if frame.method == 0:  # control: answer a ping with a pong
                    if headers.get("type") == "ping":
                        pong = Frame()
                        h = pong.headers.add()
                        h.key, h.value = "type", "pong"
                        pong.service, pong.method, pong.SeqID, pong.LogID = frame.service, 0, 0, 0
                        await ws.send(pong.SerializeToString())
                    continue
                waiter = self.waiting.get(headers.get("message_id", ""))
                if waiter is not None and not waiter.done():
                    try:
                        code = json.loads(frame.payload.decode("utf-8")).get("code")
                    except ValueError:
                        code = None
                    waiter.set_result(code)
                else:
                    self.stats["late_acks"] += 1
        finally:
            self.connections.pop(device, None)

    async def push(self, event: dict[str, Any]) -> dict[str, Any]:
        """One delivery attempt of `event` to one random client; True when it answered
        200 within the three seconds."""
        if not self.connections:
            return {"acked": False, "why": "no_connection"}
        device = random.choice(sorted(self.connections))  # noqa: S311 — the platform's own choice
        ws = self.connections[device]
        frame = Frame()
        push_id = secrets.token_hex(8)
        for key, value in (("type", "event"), ("message_id", push_id), ("sum", "1"),
                           ("seq", "0"), ("trace_id", secrets.token_hex(8))):
            h = frame.headers.add()
            h.key, h.value = key, value
        frame.service, frame.method, frame.SeqID, frame.LogID = 1, 1, 0, 0
        frame.payload = json.dumps(event).encode("utf-8")
        waiter: asyncio.Future = asyncio.get_running_loop().create_future()
        self.waiting[push_id] = waiter
        started = time.monotonic()
        self.stats["pushes"] += 1
        try:
            await ws.send(frame.SerializeToString())
            code = await asyncio.wait_for(waiter, ACK_SECONDS)
        except (TimeoutError, websockets.ConnectionClosed):
            return {"acked": False, "why": "no_answer_in_3s", "device": device}
        finally:
            self.waiting.pop(push_id, None)
        self.stats["acks"] += 1
        return {"acked": code == 200, "code": code, "device": device,
                "seconds": round(time.monotonic() - started, 3)}

    async def deliver(self, event: dict[str, Any]) -> dict[str, Any]:
        first = await self.push(event)
        if not first["acked"]:
            asyncio.get_running_loop().create_task(self.repush(event))
        return first

    async def repush(self, event: dict[str, Any]) -> None:
        for _ in range(MAX_REPUSH):
            await asyncio.sleep(self.retry)
            self.stats["repushes"] += 1
            if (await self.push(event))["acked"]:
                return

    async def drop(self) -> int:
        open_now = list(self.connections.values())
        for ws in open_now:
            await ws.close()
        return len(open_now)

    # ── what a person does in the chat application ───────────────────────────────

    def message_event(self, body: dict[str, Any]) -> dict[str, Any]:
        open_id = str(body["open_id"])
        chat_type = body.get("chat_type") or "p2p"
        chat_id = body.get("chat_id") or f"oc_p2p_{open_id[3:]}"
        message_id = "om_" + secrets.token_hex(12)
        now_ms = str(int(time.time() * 1000) - int(float(body.get("age_seconds") or 0) * 1000))
        tenant = body.get("tenant_key") or "tenant-e2e"
        self.messages[message_id] = {"chat_id": chat_id, "open_id": open_id,
                                     "chat_type": chat_type}
        mentions = []
        text = str(body.get("text") or "")
        if chat_type == "group":
            mentions = [{"key": "@_user_1", "id": {"open_id": "ou_the_bot"}, "name": "bot",
                         "mentioned_type": "bot", "tenant_key": tenant}]
            text = "@_user_1 " + text
        message_type = body.get("message_type") or "text"
        return {
            "schema": "2.0",
            "header": {"event_id": secrets.token_hex(16), "event_type": "im.message.receive_v1",
                       "create_time": now_ms, "token": "",
                       "app_id": body.get("app_id") or self.app_id, "tenant_key": tenant},
            "event": {
                "sender": {"sender_id": {"open_id": open_id, "union_id": "on_" + open_id[3:],
                                         "user_id": None},
                           "sender_type": body.get("sender_type") or "user",
                           "tenant_key": body.get("sender_tenant_key") or tenant},
                "message": {"message_id": message_id, "create_time": now_ms,
                            "chat_id": chat_id, "chat_type": chat_type,
                            "message_type": message_type,
                            "content": json.dumps({"text": text} if message_type == "text"
                                                  else {"image_key": "img_x"}, ensure_ascii=False),
                            "mentions": mentions},
            },
        }


def handler_for(platform: Platform, ws_port: int) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args: Any) -> None:  # quiet
            return

        def _body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            try:
                parsed = json.loads(raw.decode("utf-8")) if raw else {}
            except ValueError:
                parsed = {}
            return parsed if isinstance(parsed, dict) else {}

        def _answer(self, document: Any, status: int = 200) -> None:
            data = json.dumps(document, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _on_loop(self, coroutine: Any, timeout: float = 30) -> Any:
            assert platform.loop is not None
            return asyncio.run_coroutine_threadsafe(coroutine, platform.loop).result(timeout)

        def _bot(self) -> bool:
            token = (self.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
            return token in platform.tenant_tokens

        def do_GET(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path
            if path == "/_test/outbox":
                with platform.lock:
                    return self._answer({"messages": list(platform.outbox)})
            if path == "/_test/stats":
                return self._answer({**platform.stats, "connections": len(platform.connections)})
            return self._answer({"code": 404, "msg": "not found"}, 404)

        def do_POST(self) -> None:  # noqa: N802
            parts = urlsplit(self.path)
            path, body = parts.path, self._body()
            if path == "/callback/ws/endpoint":
                if (body.get("AppID"), body.get("AppSecret")) != (platform.app_id,
                                                                  platform.app_secret):
                    platform.stats["refused_secrets"] += 1
                    return self._answer({"code": 1000040344, "msg": "invalid app credential"})
                device = secrets.token_hex(6)
                return self._answer({"code": 0, "msg": "ok", "data": {
                    "URL": f"ws://127.0.0.1:{ws_port}/ws?device_id={device}&service_id=1",
                    "ClientConfig": {"ReconnectCount": -1, "ReconnectInterval": 1,
                                     "ReconnectNonce": 1, "PingInterval": 5}}})
            if path == "/open-apis/auth/v3/tenant_access_token/internal":
                if (body.get("app_id"), body.get("app_secret")) != (platform.app_id,
                                                                    platform.app_secret):
                    platform.stats["refused_secrets"] += 1
                    return self._answer({"code": 10014, "msg": "app secret invalid"})
                token = "t-" + secrets.token_hex(16)
                platform.tenant_tokens.add(token)
                return self._answer({"code": 0, "msg": "ok", "tenant_access_token": token,
                                     "expire": 7200})
            if path == "/open-apis/im/v1/messages" or (
                    path.startswith("/open-apis/im/v1/messages/") and path.endswith("/reply")):
                if not self._bot():
                    return self._answer({"code": 99991663, "msg": "invalid access token"}, 400)
                if path.endswith("/reply"):
                    origin = platform.messages.get(path.split("/")[-2])
                    if origin is None:
                        return self._answer({"code": 230002, "msg": "message not found"}, 400)
                    to = {"chat_id": origin["chat_id"], "chat_type": origin["chat_type"],
                          "open_id": origin["open_id"] if origin["chat_type"] == "p2p" else None,
                          "reply_to": path.split("/")[-2]}
                else:
                    kind = (parse_qs(parts.query).get("receive_id_type") or ["open_id"])[0]
                    receive_id = str(body.get("receive_id") or "")
                    to = {"chat_id": (receive_id if kind == "chat_id"
                                      else f"oc_p2p_{receive_id[3:]}"),
                          "chat_type": "p2p" if kind == "open_id" else "group",
                          "open_id": receive_id if kind == "open_id" else None, "reply_to": None}
                try:
                    text = json.loads(str(body.get("content") or "{}")).get("text", "")
                except ValueError:
                    text = ""
                uuid = str(body.get("uuid") or "")
                with platform.lock:
                    if uuid and uuid in platform.sent_uuids:   # sent already: nothing new
                        return self._answer({"code": 0, "msg": "success", "data": {
                            "message_id": platform.sent_uuids[uuid]}})
                    message_id = "om_" + secrets.token_hex(12)
                    if uuid:
                        platform.sent_uuids[uuid] = message_id
                    platform.outbox.append({**to, "message_id": message_id, "uuid": uuid or None,
                                            "api": "reply" if path.endswith("/reply") else "create",
                                            "msg_type": body.get("msg_type"), "text": text,
                                            "at": time.time()})
                return self._answer({"code": 0, "msg": "success",
                                     "data": {"message_id": message_id}})
            if path == "/_test/send":
                event = platform.message_event(body)
                outcome = self._on_loop(platform.deliver(event))
                return self._answer({"message_id": event["event"]["message"]["message_id"],
                                     **outcome})
            if path == "/_test/resend":   # the platform pushes an event it already pushed
                event = body.get("event") or {}
                return self._answer(self._on_loop(platform.push(event)))
            if path == "/_test/event":    # build an event without sending it
                return self._answer({"event": platform.message_event(body)})
            if path == "/_test/drop":
                return self._answer({"closed": self._on_loop(platform.drop())})
            return self._answer({"code": 404, "msg": "not found"}, 404)

    return Handler


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--http-port", type=int, required=True)
    parser.add_argument("--ws-port", type=int, required=True)
    parser.add_argument("--app-id", required=True)
    parser.add_argument("--app-secret-file", required=True)
    parser.add_argument("--retry", type=float, default=4.0)
    args = parser.parse_args()
    with open(args.app_secret_file, encoding="utf-8") as handle:
        secret = handle.read().strip()
    platform = Platform(args.app_id, secret, args.retry)
    platform.loop = asyncio.get_running_loop()
    http = ThreadingHTTPServer(("127.0.0.1", args.http_port), handler_for(platform, args.ws_port))
    threading.Thread(target=http.serve_forever, daemon=True).start()
    async with websockets.serve(platform.serve_ws, "127.0.0.1", args.ws_port):
        print(f"fake feishu: http {args.http_port}, ws {args.ws_port}", flush=True)
        await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
