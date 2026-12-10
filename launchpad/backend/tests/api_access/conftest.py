"""Fixtures of the `/v1` access-credential suite (`docs/cn/interfaces/api-access.md`): the
console with unified sign-in against the fake provider (the delegation suite's), a program
without a session, and the walks a person makes — asking for a credential in the console,
confirming a program's pairing — each of which passes through the provider's password page.
"""

from __future__ import annotations

import urllib.parse
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from starlette.testclient import TestClient

from app.core.config import get_settings
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.models.ledger import ApiCredential, ApiPairing, PendingRevocation
from app.services import api_access, coa_delegation, token_revocation
from tests.coa_delegation.conftest import (  # noqa: F401 — fixtures
    ADA,
    BOB,
    admin,
    app,
    attached,
    browser,
    carrier_on,
    coa_target,
    console,
    data,
    provider,
    s3,
    signed_in,
    signer,
    sso,
    user_of,
)
from tests.oidc_fakes import CONSOLE

WS = DEFAULT_WORKSPACE_ID
PAGE = "/v2/api-access"


@pytest.fixture
def program(app):  # noqa: F811
    """A program: no cookie jar of a person, its own source address."""
    with TestClient(app, base_url=CONSOLE, follow_redirects=False,
                    client=("198.51.100.7", 40000)) as client:
        yield client


class Clock:
    """`api_access.clock`, movable."""

    def __init__(self) -> None:
        self.offset = timedelta(0)

    def now(self) -> datetime:
        return datetime.now(UTC) + self.offset

    def forward(self, **delta: float) -> None:
        self.offset += timedelta(**delta)


@pytest.fixture
def clock(monkeypatch) -> Clock:
    moved = Clock()
    monkeypatch.setattr(api_access.clock, "now", moved.now)
    return moved


def reauth(client, provider, redirect: str, claims=ADA, **overrides: Any):  # noqa: F811
    """The person enters the password again at the provider and is sent back."""
    return client.get("/api/auth/oidc/callback",
                      params=provider.authorize(redirect, **{**claims, **overrides}))


def without_the_password(redirect: str) -> str:
    """The address the console sends the browser to, with the two parameters that ask the
    provider for the password again removed — what a script in the page, or the person at
    the keyboard, can do to it before following it."""
    url = urllib.parse.urlsplit(redirect)
    query = [(key, value) for key, value in urllib.parse.parse_qsl(url.query)
             if key not in ("prompt", "max_age")]
    return urllib.parse.urlunsplit(url._replace(query=urllib.parse.urlencode(query)))


def resumed(client, provider, redirect: str, claims=ADA, **overrides: Any):  # noqa: F811
    """The browser follows the address WITHOUT those parameters: the provider shows no
    password page and answers from the session it already has with the person."""
    return client.get("/api/auth/oidc/callback", params=provider.resume(
        without_the_password(redirect), **{**claims, **overrides}))


def ask(client, name: str = "notebook", workspace_id: str = WS):
    return client.post("/api/auth/api-credentials",
                       json={"name": name, "workspace_id": workspace_id})


def console_credential(client, provider, claims=ADA, name: str = "notebook") -> dict:  # noqa: F811
    """A credential asked for in the console, through the password page, collected."""
    asked = ask(client, name)
    assert asked.status_code == 200, asked.text
    back = reauth(client, provider, asked.json()["redirect"], claims)
    assert back.status_code == 302, back.text
    assert back.headers["location"] == f"{PAGE}?view=issued&confirmed=1", back.headers
    got = client.post("/api/auth/api-credentials/collect")
    assert got.status_code == 201, got.text
    return got.json()


def start(program, **said: Any) -> dict:  # noqa: F811
    opened = program.post("/v1/auth/pairings", json=said or {"client_name": "lpapi"})
    assert opened.status_code == 200, opened.text
    return opened.json()


def poll(program, device_code: str):  # noqa: F811
    return program.post("/v1/auth/pairings/token", json={"device_code": device_code})


def approve(client, provider, user_code: str, claims=ADA, workspace_id: str = WS, **overrides):  # noqa: F811
    """The person confirms `user_code` and enters the password again."""
    asked = client.post(f"/api/auth/pairings/{user_code}/approve",
                        json={"workspace_id": workspace_id})
    assert asked.status_code == 200, asked.text
    return reauth(client, provider, asked.json()["redirect"], claims, **overrides)


def paired(program, client, provider, claims=ADA, **said: Any) -> dict:  # noqa: F811
    """A program paired by the person on `client`; returns the token answer + the start."""
    opened = start(program, **said)
    back = approve(client, provider, opened["user_code"], claims)
    assert back.headers["location"] == f"{PAGE}?view=pair&confirmed=1", back.headers
    got = poll(program, opened["device_code"])
    assert got.status_code == 200, got.text
    return {**got.json(), "start": opened}


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def me(program, token: str):  # noqa: F811
    return program.get("/v1/me", headers=bearer(token))


def credentials(user_id: str | None = None) -> list[ApiCredential]:
    db = SessionLocal()
    try:
        query = db.query(ApiCredential)
        if user_id is not None:
            query = query.filter(ApiCredential.user_id == user_id)
        rows = query.order_by(ApiCredential.created_at).all()
        for row in rows:
            db.expunge(row)
        return rows
    finally:
        db.close()


def pairings() -> list[ApiPairing]:
    db = SessionLocal()
    try:
        rows = db.query(ApiPairing).all()
        for row in rows:
            db.expunge(row)
        return rows
    finally:
        db.close()


def kept_token(row: ApiCredential) -> str | None:
    """The refresh token a credential keeps, in the clear."""
    return coa_delegation.unseal(row.refresh_token, get_settings())


def owed(*, held: bool = False) -> list[str | None]:
    """The refresh tokens waiting in the revocation queue, in the clear."""
    db = SessionLocal()
    try:
        rows = db.query(PendingRevocation).filter(PendingRevocation.held.is_(held)).all()
        return [coa_delegation.unseal(row.refresh_token, get_settings()) for row in rows]
    finally:
        db.close()


def revoked(provider) -> list[str]:  # noqa: F811
    token_revocation.drain()
    return [form["token"] for form in provider.revocations]
