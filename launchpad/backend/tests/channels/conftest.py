"""Fixtures of the chat-channel suite (`docs/cn/interfaces/channels.md`): the access-credential
suite's console, provider and program, plus the channel's process — a client on the host
itself, with a channel key — and the walk a person makes to bind their account to a sender.
"""

from __future__ import annotations

from typing import Any

import pytest
from starlette.testclient import TestClient

from app.core.db import SessionLocal
from app.models.ledger import (
    ApiPairing,
    Channel,
    ChannelBinding,
    ChannelBindingEvent,
    ChannelPairing,
)
from app.services import channels
from tests.api_access.conftest import (  # noqa: F401 — fixtures
    ADA,
    BOB,
    PAGE,
    WS,
    admin,
    app,
    attached,
    bearer,
    browser,
    carrier_on,
    clock,
    coa_target,
    console,
    credentials,
    data,
    owed,
    program,
    provider,
    reauth,
    revoked,
    s3,
    signed_in,
    signer,
)
from tests.coa_delegation.conftest import make_agent
from tests.oidc_fakes import CONSOLE

APP_ID = "cli_a1b2c3d4e5f6"
TENANT = "t0a1b2c3d4"
KEY = "X-Launchpad-Channel"
SENDER = "X-Launchpad-Channel-Subject"


def sender(open_id: str, *, app_id: str = APP_ID, tenant: str = TENANT) -> str:
    return f"{app_id}:{tenant}:{open_id}"


S1, S2, S3 = sender("ou_first0001"), sender("ou_second002"), sender("ou_third0003")


@pytest.fixture
def bot(app):  # noqa: F811
    """The channel's process: on the host itself, straight to the back end's loopback
    port — no entrance in between, so no forwarding header."""
    with TestClient(app, base_url=CONSOLE, follow_redirects=False,
                    client=("127.0.0.1", 40100)) as client:
        yield client


def channel(agent=None, *, name: str = "数据助手", app_id: str = APP_ID,
            tenant: str | None = TENANT) -> dict[str, Any]:
    """A registered channel: `{id, key, agent, headers}`."""
    agent = agent or make_agent()
    db = SessionLocal()
    try:
        row, key = channels.register(db, kind="feishu", workspace_id=WS, agent_id=agent.id,
                                     name=name, app_id=app_id, tenant_key=tenant,
                                     created_by="operator")
        return {"id": row.id, "key": key, "agent": agent, "headers": {KEY: key}, "name": name}
    finally:
        db.close()


def open_binding(bot, ch, subject: str = S1):  # noqa: F811
    return bot.post("/v1/channel/bindings", json={"sender": subject}, headers=ch["headers"])


def opened(bot, ch, subject: str = S1) -> dict[str, Any]:  # noqa: F811
    answer = open_binding(bot, ch, subject)
    assert answer.status_code == 200, answer.text
    return answer.json()


def confirm(client, provider, code: str, claims=ADA, **overrides):  # noqa: F811
    """The person confirms the binding request `code` and enters the password again."""
    asked = client.post(f"/api/auth/channel-bindings/{code}/approve")
    assert asked.status_code == 200, asked.text
    return reauth(client, provider, asked.json()["redirect"], claims, **overrides)


def number(client, code: str) -> str:
    shown = client.get(f"/api/auth/channel-bindings/{code}/number")
    assert shown.status_code == 200, shown.text
    return shown.json()["number"]


def hand_in(bot, ch, device_code: str, digits: str | None, subject: str | None = S1):  # noqa: F811
    headers = {**ch["headers"], **({SENDER: subject} if subject else {})}
    body = {"device_code": device_code, **({"number": digits} if digits is not None else {})}
    return bot.post("/v1/channel/bindings/token", json=body, headers=headers)


def bound(bot, client, provider, ch, subject: str = S1, claims=ADA) -> dict[str, Any]:  # noqa: F811
    """The whole binding of `subject` to the account signed in on `client`."""
    request = opened(bot, ch, subject)
    back = confirm(client, provider, request["code"], claims)
    assert back.status_code == 302 and "confirmed=1" in back.headers["location"], back.headers
    got = hand_in(bot, ch, request["device_code"], number(client, request["code"]), subject)
    assert got.status_code == 200, got.text
    return {**got.json(), "request": request}


def via(ch, token: str, subject: str = S1) -> dict[str, str]:
    """The headers of a turn through the channel, as its process sends them."""
    return {**bearer(token), **ch["headers"], SENDER: subject}


def rows(model) -> list[Any]:
    db = SessionLocal()
    try:
        found = db.query(model).all()
        for row in found:
            db.expunge(row)
        return found
    finally:
        db.close()


def events() -> list[tuple[str, str | None, str, str]]:
    """The binding record, oldest first: `(event, reason, sender, account)`."""
    return [(e.event, e.why, e.subject, e.username)
            for e in sorted(rows(ChannelBindingEvent), key=lambda e: e.id)]


__all__ = ["ApiPairing", "Channel", "ChannelBinding", "ChannelPairing", "PAGE"]
