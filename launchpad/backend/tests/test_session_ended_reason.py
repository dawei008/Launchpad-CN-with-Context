"""Somebody whose session was ended while they were using the console is told why.

A person an administrator has just disabled, or whose account has run out, is not put
back on the sign-in page without a word, to sign in once more and read the reason there.
The reason is part of the refusal and of
`GET /api/auth/status` — but only for a request that carries a session cookie this console
signed for that very account. Nothing here answers a question about a login name: a
request without such a cookie reads `auth.required` and nothing else.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.core.db import SessionLocal
from app.main import create_app
from app.models.ledger import User
from app.services import users as users_service
from tests import accounts

ADMIN = {"username": "operator", "password": "s3cret-pass"}
PROBE = "/api/agents"


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setenv("LAUNCHPAD_AUTH_USERNAME", ADMIN["username"])
    monkeypatch.setenv("LAUNCHPAD_AUTH_PASSWORD", ADMIN["password"])
    get_settings.cache_clear()
    yield create_app()
    get_settings.cache_clear()


@pytest.fixture
def admin(app) -> TestClient:
    with TestClient(app) as client:
        assert client.post("/api/auth/login", json=ADMIN).status_code == 200
        yield client


@pytest.fixture
def member(app) -> TestClient:
    with TestClient(app) as client:
        accounts.member(client, "ada")
        assert client.get(PROBE).status_code == 200
        yield client


def _user_id(username: str = "ada") -> str:
    db = SessionLocal()
    try:
        user = users_service.find_by_username(db, username)
        assert user is not None
        return user.id
    finally:
        db.close()


def _refusal(client: TestClient) -> dict:
    answer = client.get(PROBE)
    assert answer.status_code == 401, answer.text
    body = answer.json()
    assert body["code"] == "auth.required"
    return body


def _reason(client: TestClient) -> str | None:
    """What the refused request says, and that the status route says the same."""
    detail = _refusal(client)["detail"] or {}
    status = client.get("/api/auth/status").json()
    assert status["authenticated"] is False
    assert status["session_ended"] == detail.get("reason")
    # nothing about the account itself comes with the reason
    assert status["username"] is None and status["email"] is None
    return detail.get("reason")


def test_disabled_while_signed_in_reads_account_disabled(admin, member):
    assert admin.patch(f"/api/users/{_user_id()}", json={"status": "disabled"}).status_code == 200
    assert _reason(member) == "auth.account_disabled"


def test_expired_while_signed_in_reads_account_expired(member):
    db = SessionLocal()
    try:
        user = db.get(User, _user_id())
        user.expires_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=1)
        db.commit()
    finally:
        db.close()
    assert _reason(member) == "auth.account_expired"


def test_deleted_while_signed_in_reads_account_removed(admin, member):
    assert admin.delete(f"/api/users/{_user_id()}").status_code == 200
    assert _reason(member) == "auth.account_removed"


def test_signed_out_in_another_tab_reads_session_ended(app, member):
    # the same account's second tab: its own client, the same session cookie
    with TestClient(app) as other:
        for cookie in member.cookies.jar:
            other.cookies.set(cookie.name, cookie.value, domain=cookie.domain, path=cookie.path)
        assert other.get(PROBE).status_code == 200
        assert other.post("/api/auth/logout").status_code == 200
    assert _reason(member) == "auth.session_ended"


def test_a_request_without_a_session_learns_nothing(app, admin, member):
    assert admin.patch(f"/api/users/{_user_id()}", json={"status": "disabled"}).status_code == 200
    with TestClient(app) as stranger:
        body = _refusal(stranger)
        assert body["detail"] is None
        status = stranger.get("/api/auth/status").json()
        assert status["session_ended"] is None
        # a cookie nobody signed is no session either
        stranger.cookies.set("launchpad_session", "3:ada:u-1:0:9999999999.deadbeef", path="/api")
        assert _refusal(stranger)["detail"] is None
        assert stranger.get("/api/auth/status").json()["session_ended"] is None


def test_a_live_session_has_no_reason(member):
    status = member.get("/api/auth/status").json()
    assert status["authenticated"] is True
    assert status["session_ended"] is None
