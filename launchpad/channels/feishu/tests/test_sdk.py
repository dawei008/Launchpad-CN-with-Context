"""The process as it runs — `python -m feishu_channel`, the platform's own SDK — against the
stand-in platform (`fake_feishu.py`) and a stand-in for Launchpad's loopback API: the long
connection it opens itself, the three seconds, an event delivered again, a dropped
connection, the two ways it writes, and what its log holds."""

from __future__ import annotations

import http.server
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from .conftest import AGENT, APP, HANDED, KEY, REQUEST, TENANT, subject

HERE = Path(__file__).resolve().parent
QUESTION = "what was revenue in the third quarter"


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


class Launchpad(http.server.BaseHTTPRequestHandler):
    """Launchpad's loopback API, scripted; `calls` is what the process sent."""

    calls: list[dict[str, Any]] = []
    replaced: list[str] = []

    def log_message(self, *_args: Any) -> None:
        return

    def _handle(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}") if length else None
        type(self).calls.append({"method": self.command, "path": self.path, "body": body,
                                 "headers": {k.lower(): v for k, v in self.headers.items()}})
        if self.path == "/v1/channel/bindings":
            status, document = 200, REQUEST
        elif self.path == "/v1/channel/bindings/token":
            status, document = 200, {**HANDED, "replaced": type(self).replaced}
        elif self.path == f"/v1/agents/{AGENT}/invoke":
            status, document = 200, {"text": "forty-two", "session_id": "s-1"}
        elif self.path == "/v1/me":
            status, document = 200, {"username": "ada", "expires_at": "E"}
        else:
            status, document = 404, {"code": "not.scripted"}
        data = json.dumps(document).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = _handle  # noqa: N815


@pytest.fixture
def running(tmp_path):
    """The stand-in platform, Launchpad's stand-in and the process between them."""
    Launchpad.calls, Launchpad.replaced = [], []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Launchpad)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    app_secret = secrets.token_urlsafe(24)
    (tmp_path / "app-secret").write_text(app_secret)
    credentials = tmp_path / "credentials"
    credentials.mkdir()
    (credentials / "app-secret").write_text(app_secret)
    (credentials / "channel-key").write_text(KEY)
    http_port, ws_port = free_port(), free_port()
    quiet = {"PATH": os.environ["PATH"], "NO_PROXY": "*", "no_proxy": "*"}
    platform_log = (tmp_path / "platform.log").open("w")
    platform = subprocess.Popen(  # noqa: S603
        [sys.executable, str(HERE / "fake_feishu.py"), "--http-port", str(http_port),
         "--ws-port", str(ws_port), "--app-id", APP, "--app-secret-file",
         str(tmp_path / "app-secret"), "--retry", "2"],
        env=quiet, stdout=platform_log, stderr=subprocess.STDOUT)
    base = f"http://127.0.0.1:{http_port}"

    def ask(method: str, path: str, body: Any = None) -> dict[str, Any]:
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(base + path, data=data, method=method)  # noqa: S310
        with urllib.request.urlopen(request, timeout=40) as response:  # noqa: S310
            return json.loads(response.read().decode())

    def until(check, seconds: float = 15) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                if check():
                    return True
            except OSError:
                pass
            time.sleep(0.1)
        return False

    assert until(lambda: ask("GET", "/_test/stats") is not None)
    log_path = tmp_path / "process.log"
    process_log = log_path.open("w")
    process = subprocess.Popen(  # noqa: S603
        [sys.executable, "-m", "feishu_channel"], cwd=HERE.parent,
        env={**quiet, "FEISHU_APP_ID": APP, "FEISHU_TENANT_KEY": TENANT,
             "LAUNCHPAD_AGENT_ID": AGENT, "FEISHU_DOMAIN": base,
             "LAUNCHPAD_URL": f"http://127.0.0.1:{server.server_address[1]}",
             "CREDENTIALS_DIRECTORY": str(credentials), "STATE_DIRECTORY": str(tmp_path / "state")},
        stdout=process_log, stderr=subprocess.STDOUT)
    (tmp_path / "state").mkdir()
    try:
        assert until(lambda: ask("GET", "/_test/stats")["connections"] == 1), log_path.read_text()

        def say(open_id: str, text: str, **more: Any) -> dict[str, Any]:
            return ask("POST", "/_test/send", {"open_id": open_id, "text": text,
                                               "tenant_key": TENANT, **more})

        def answers(message_id: str, seconds: float = 10) -> list[dict[str, Any]]:
            until(lambda: any(m["reply_to"] == message_id
                              for m in ask("GET", "/_test/outbox")["messages"]), seconds)
            return [m for m in ask("GET", "/_test/outbox")["messages"]
                    if m["reply_to"] == message_id]

        yield {"ask": ask, "say": say, "answers": answers, "until": until, "log": log_path,
               "app_secret": app_secret}
    finally:
        for started in (process, platform):
            started.terminate()
        server.shutdown()


def test_the_process_end_to_end_with_the_platforms_own_sdk(running):
    ask, say, answers = running["ask"], running["say"], running["answers"]
    first = "ou_first0001"

    # an unbound sender's question: answered within the platform's three seconds, by a
    # reply, with the binding instructions; Launchpad was asked for a request and no more
    sent = say(first, QUESTION)
    assert sent["acked"] and sent["seconds"] < 3
    (reply,) = answers(sent["message_id"])
    assert reply["api"] == "reply" and reply["uuid"] and "BCDFG-HJKLM" in reply["text"]
    (call,) = Launchpad.calls
    assert call["path"] == "/v1/channel/bindings" and call["body"] == {"sender": subject(first)}
    assert call["headers"]["x-launchpad-channel"] == KEY and "authorization" not in call["headers"]

    # the number, from the sender the request waits for; the back end names a sender whose
    # binding ended: that one — nobody else — is written to, by the one notice
    Launchpad.replaced = [subject("ou_second002")]
    sent = say(first, "482913")
    (reply,) = answers(sent["message_id"])
    assert "绑定完成：账户 ada" in reply["text"]
    collect = Launchpad.calls[-1]
    assert collect["path"] == "/v1/channel/bindings/token"
    assert collect["headers"]["x-launchpad-channel-subject"] == subject(first)
    assert running["until"](lambda: any(m["api"] == "create"
                                         for m in ask("GET", "/_test/outbox")["messages"]))
    notices = [m for m in ask("GET", "/_test/outbox")["messages"] if m["api"] == "create"]
    assert [(m["open_id"], m["chat_type"]) for m in notices] == [("ou_second002", "p2p")]
    assert "另一个飞书用户" in notices[0]["text"] and notices[0]["uuid"]

    # a turn: the three headers; the answer is a reply
    sent = say(first, QUESTION)
    (reply,) = answers(sent["message_id"])
    assert reply["text"] == "forty-two" and reply["api"] == "reply"
    invoke = next(c for c in Launchpad.calls if c["path"].endswith("/invoke"))
    assert invoke["headers"]["authorization"] == f"Bearer {HANDED['access_token']}"
    assert invoke["headers"]["x-launchpad-channel"] == KEY
    assert invoke["headers"]["x-launchpad-channel-subject"] == subject(first)

    # the platform delivers at least once: the same event three times, one answer
    before = len([c for c in Launchpad.calls if c["path"].endswith("/invoke")])
    event = ask("POST", "/_test/event", {"open_id": first, "text": QUESTION,
                                         "tenant_key": TENANT})["event"]
    pushes = [ask("POST", "/_test/resend", {"event": event}) for _ in range(3)]
    assert all(p["acked"] for p in pushes)
    assert len(answers(event["event"]["message"]["message_id"])) == 1
    time.sleep(1)
    assert len(answers(event["event"]["message"]["message_id"], 1)) == 1
    assert len([c for c in Launchpad.calls if c["path"].endswith("/invoke")]) == before + 1

    # what is not a person of this organization in a direct chat
    calls = len(Launchpad.calls)
    stranger = say("ou_stranger01", QUESTION, tenant_key="another")
    guest = say("ou_guest00001", QUESTION, sender_tenant_key="another")
    other_app = say("ou_first0001", QUESTION, app_id="cli_another")
    group = say(first, QUESTION, chat_type="group", chat_id="oc_room")
    assert stranger["acked"] and guest["acked"] and other_app["acked"]
    (in_group,) = answers(group["message_id"])
    assert "单聊" in in_group["text"]
    for ignored in (stranger, guest, other_app):
        assert answers(ignored["message_id"], 1) == []
    assert len(Launchpad.calls) == calls

    # the platform drops the connection: the SDK comes back by itself
    assert ask("POST", "/_test/drop")["closed"] == 1
    assert running["until"](lambda: ask("GET", "/_test/stats")["connections"] == 1)
    sent = say(first, "我是谁")
    (reply,) = answers(sent["message_id"])
    assert "当前绑定：账户 ada" in reply["text"]
    assert ask("GET", "/_test/stats")["connected_total"] == 2

    # the log: who and what happened, in tails and ids — no address of the long
    # connection, nothing anybody wrote, no secret
    log = running["log"].read_text()
    assert "bound: credential c-1 of account ada" in log and "…st0001" in log
    assert "another" in log                                  # the ignored organization, once
    for absent in ("device_id=", "service_id=", "ws://", QUESTION, "482913", "forty-two",
                   KEY, HANDED["access_token"], running["app_secret"], REQUEST["device_code"],
                   "ou_first0001"):
        assert absent not in log, absent
