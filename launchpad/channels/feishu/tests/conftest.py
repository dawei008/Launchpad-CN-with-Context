"""A channel with stand-ins on both sides: Launchpad's answers are scripted per path, the
messenger records what would be sent. Messages are handled on the calling thread."""

from __future__ import annotations

import time
from typing import Any

import pytest

from feishu_channel.channel import Channel, Incoming
from feishu_channel.store import Store

APP, TENANT, AGENT = "cli_a1b2c3d4e5f6", "t0a1b2c3d4", "agent-1"
KEY = "lpch_" + "k" * 43


class Now:
    def submit(self, fn, *args):
        fn(*args)


class FakeLaunchpad:
    """Scripted answers: `answers[(method, path)]` is `(status, document)` or a callable
    `(body, credential, subject) -> (status, document)`. Every call is recorded."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.answers: dict[tuple[str, str], Any] = {}

    def call(self, method, path, body=None, *, credential=None, subject=None, timeout=30):
        self.calls.append({"method": method, "path": path, "body": body,
                           "credential": credential, "subject": subject})
        answer = self.answers.get((method, path), (404, {"code": "not.scripted"}))
        return answer(body, credential, subject) if callable(answer) else answer

    def paths(self) -> list[str]:
        return [call["path"] for call in self.calls]


class FakeMessenger:
    def __init__(self) -> None:
        self.replies: list[tuple[str, str, str]] = []
        self.notices: list[tuple[str, str, str]] = []

    def reply(self, message_id, text, uuid):
        self.replies.append((message_id, text, uuid))

    def notify(self, open_id, text, uuid):
        self.notices.append((open_id, text, uuid))

    def said(self) -> list[str]:
        return [text for _id, text, _uuid in self.replies]


@pytest.fixture
def world(tmp_path):
    launchpad, messenger = FakeLaunchpad(), FakeMessenger()
    store = Store(tmp_path / "store.db", KEY)
    slept: list[float] = []
    channel = Channel(app_id=APP, tenant_key=TENANT, agent_id=AGENT, launchpad=launchpad,
                      store=store, messenger=messenger, pool=Now(), sleep=slept.append)
    channel.slept = slept   # the waits before asking the back end again, not waited here
    return channel, launchpad, messenger, store


_ids = iter(range(1, 10_000))


def message(text: str = "revenue by region", *, open_id: str = "ou_first0001", **over: Any):
    values = {"app_id": APP, "header_tenant": TENANT, "sender_tenant": TENANT,
              "sender_type": "user", "open_id": open_id, "chat_type": "p2p",
              "message_type": "text", "message_id": f"om_{next(_ids):06d}",
              "created_ms": int(time.time() * 1000), "text": text}
    return Incoming(**{**values, **over})


def subject(open_id: str = "ou_first0001") -> str:
    return f"{APP}:{TENANT}:{open_id}"


REQUEST = {"device_code": "lpdc_" + "d" * 43, "code": "BCDFG-HJKLM",
           "page": "https://console.example/v2/api-access?view=bind", "sender": "…st0001",
           "expires_in": 600, "interval": 3}
HANDED = {"access_token": "lpat_" + "a" * 43, "token_type": "Bearer",
          "expires_at": "2026-12-17T10:00:00+08:00", "username": "ada", "workspace_id": "default",
          "credential_id": "c-1", "agent_id": AGENT, "replaced": []}


def bind(world, open_id: str = "ou_first0001", handed: dict | None = None) -> None:
    """Bind `open_id` (to ada unless `handed` says otherwise)."""
    channel, launchpad, _messenger, _store = world
    launchpad.answers[("POST", "/v1/channel/bindings")] = (200, REQUEST)
    launchpad.answers[("POST", "/v1/channel/bindings/token")] = (200, handed or HANDED)
    channel.on_event(message("绑定", open_id=open_id))
    channel.on_event(message("482913", open_id=open_id))
