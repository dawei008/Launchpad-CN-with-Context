"""Identity-provider accounts in the Users console: the approval of a first sign-in,
the account lifecycle, and the admin management surface (/api/users). The provider legs
of the sign-in itself are in `test_oidc_login.py`."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.errors import AppError
from app.main import create_app
from app.models.ledger import User
from app.services import users as users_service
from tests import accounts

ADMIN = {"username": "operator", "password": "s3cret-pass"}
# A member-reachable route, used here purely as a "is this session live"
# probe.
MEMBER_PROBE = "/api/agents"
MEMBER = {"username": "qa-user", "email": "qa-user@acme.example"}


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setenv("LAUNCHPAD_AUTH_USERNAME", ADMIN["username"])
    monkeypatch.setenv("LAUNCHPAD_AUTH_PASSWORD", ADMIN["password"])
    get_settings.cache_clear()
    yield create_app()
    get_settings.cache_clear()


@pytest.fixture
def anon(app) -> TestClient:
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def admin(app) -> TestClient:
    with TestClient(app) as test_client:
        assert test_client.post("/api/auth/login", json=ADMIN).status_code == 200
        yield test_client


def register(username: str = MEMBER["username"], email: str = MEMBER["email"]) -> str:
    """An identity's first sign-in through the provider: it leaves a pending account
    behind and is refused. Returns the new `users.id`."""
    return accounts.first_sign_in(username, email)


def sign_in(client: TestClient, username: str = MEMBER["username"]) -> dict:
    """What the provider callback does for an identity it vouched for; raises the
    callback's refusal (`auth.account_pending` / `_disabled` / `_expired`)."""
    return accounts.sign_in(client, username, stored(username).email)


def refusal(client: TestClient, username: str = MEMBER["username"]) -> str:
    with pytest.raises(AppError) as refused:
        sign_in(client, username)
    assert refused.value.status_code == 401
    return refused.value.code


def approve_stored(username: str = MEMBER["username"], days: int = 7) -> None:
    """Stand in for an admin approval: activate, start the validity window, and
    grant the default workspace (an approval assigns workspaces — without one the
    account reaches no workspace-scoped route)."""
    patch_stored(
        username,
        status="active",
        expires_at=datetime.now(UTC) + timedelta(days=days),
    )
    grant_default_workspace(username)


def grant_default_workspace(username: str = MEMBER["username"]) -> None:
    db = SessionLocal()
    try:
        user = users_service.find_by_username(db, username)
        assert user is not None
        users_service.set_workspace_grants(db, user, [DEFAULT_WORKSPACE_ID])
        db.commit()
    finally:
        db.close()


def member_session(app) -> TestClient:
    client = TestClient(app)
    register()
    approve_stored()
    sign_in(client)
    return client


def stored(username: str = MEMBER["username"]) -> User:
    db = SessionLocal()
    try:
        user = users_service.find_by_username(db, username)
        assert user is not None
        db.expunge(user)
        return user
    finally:
        db.close()


def patch_stored(username: str = MEMBER["username"], **fields) -> None:
    db = SessionLocal()
    try:
        user = users_service.find_by_username(db, username)
        assert user is not None
        for key, value in fields.items():
            setattr(user, key, value)
        db.commit()
    finally:
        db.close()


class TestFirstSignIn:
    def test_a_first_sign_in_awaits_admin_approval(self, anon):
        user_id = register()
        user = stored()
        assert user.id == user_id
        assert user.role == "member"
        assert user.status == "pending"
        # the clock only starts at approval, so there is no window yet
        assert user.expires_at is None
        assert (user.idp_issuer, user.idp_subject) == (
            accounts.ISSUER, accounts.subject_of(MEMBER["username"])
        )
        assert not hasattr(user, "password_hash")  # the provider owns the credential

    def test_pending_account_cannot_sign_in(self, anon):
        register()
        assert refusal(anon) == "auth.account_pending"
        assert anon.get(MEMBER_PROBE).status_code == 401
        assert stored().login_count == 0

    def test_approval_starts_the_validity_window_and_unlocks_sign_in(self, anon, admin, app):
        user_id = register()

        # one approval carries both decisions: the account is active, and these
        # are the workspaces it may work in
        approved = admin.patch(
            f"/api/users/{user_id}",
            json={"status": "active", "workspaces": [DEFAULT_WORKSPACE_ID]},
        )
        assert approved.status_code == 200
        assert approved.json()["state"] == "active"
        assert approved.json()["days_remaining"] in (89, 90)  # the default window: 90 days
        assert approved.json()["workspaces"] == [DEFAULT_WORKSPACE_ID]

        client = TestClient(app)
        sign_in(client)
        assert client.get(MEMBER_PROBE).status_code == 200

    def test_the_validity_window_length_is_configurable(self, monkeypatch, admin):
        monkeypatch.setenv("LAUNCHPAD_AUTH_ACCOUNT_VALID_DAYS", "30")
        get_settings.cache_clear()
        user_id = register()
        approved = admin.patch(f"/api/users/{user_id}", json={"status": "active"}).json()
        assert approved["days_remaining"] in (29, 30)
        assert admin.get("/api/users/stats").json()["valid_days"] == 30

    @pytest.mark.parametrize("days", [1, 30, 365])
    def test_the_approval_may_name_its_own_length(self, admin, days):
        """What the approval dialog sends when the administrator changes the 90 it shows:
        the window is exactly that long — the default is not added on top."""
        user_id = register()
        approved = admin.patch(f"/api/users/{user_id}", json={
            "status": "active", "workspace_ids": [DEFAULT_WORKSPACE_ID], "extend_days": days})
        assert approved.status_code == 200, approved.text
        assert approved.json()["days_remaining"] in (days - 1, days)

    def test_rejection_keeps_the_account_out(self, anon, admin):
        user_id = register()
        rejected = admin.patch(f"/api/users/{user_id}", json={"status": "disabled"})
        assert rejected.json()["state"] == "disabled"
        assert rejected.json()["expires_at"] is None  # never got a window
        assert refusal(anon) == "auth.account_disabled"

    def test_an_approved_account_without_a_workspace_reaches_nothing_in_one(self, admin, app):
        user_id = register()
        assert admin.patch(f"/api/users/{user_id}", json={"status": "active"}).status_code == 200
        client = TestClient(app)
        sign_in(client)
        assert client.get("/api/auth/status").json()["authenticated"] is True
        refused = client.get(MEMBER_PROBE)
        assert refused.status_code == 403 and refused.json()["code"] == "workspace.forbidden"

    def test_approved_account_can_use_the_console(self, app):
        client = member_session(app)
        status = client.get("/api/auth/status").json()
        assert status["authenticated"] is True
        assert status["username"] == MEMBER["username"]
        assert status["role"] == "member"
        assert status["email"] == MEMBER["email"]
        assert status["account_expires_at"] is not None
        assert client.get(MEMBER_PROBE).status_code == 200
        # ...but user management answers 403, not 200 (route_policy.py), and so does
        # building an agent: the account was approved without a word about permissions,
        # so it is a business user (tests/test_default_member_permissions.py).
        assert client.get("/api/users").status_code == 403
        refused = client.post("/api/agents", json={})
        assert refused.status_code == 403
        assert refused.json()["code"] == "auth.permission_required"
        assert stored().login_count == 1

    def test_accounts_are_never_created_through_the_users_api(self, admin):
        for method in ("post", "put"):
            response = getattr(admin, method)(
                "/api/users", json={"username": "eve", "email": "eve@acme.example"}
            )
            assert response.status_code == 405
        assert admin.get("/api/users").json()["total"] == 0


class TestAccountLifecycle:
    def test_expired_account_loses_an_established_session(self, app):
        client = member_session(app)
        assert client.get(MEMBER_PROBE).status_code == 200

        patch_stored(expires_at=datetime.now(UTC) - timedelta(minutes=1))
        assert client.get(MEMBER_PROBE).status_code == 401
        assert client.get(MEMBER_PROBE).json()["code"] == "auth.required"

        assert refusal(client) == "auth.account_expired"

    def test_disabled_account_loses_an_established_session(self, app):
        client = member_session(app)
        patch_stored(status="disabled")
        assert client.get(MEMBER_PROBE).status_code == 401

        assert refusal(client) == "auth.account_disabled"

    def test_deleted_account_loses_an_established_session(self, app, admin):
        client = member_session(app)
        user_id = stored().id
        assert admin.delete(f"/api/users/{user_id}").status_code == 200
        assert client.get(MEMBER_PROBE).status_code == 401


class TestAdminUserApi:
    def test_members_cannot_reach_the_management_surface(self, app):
        client = member_session(app)
        user_id = stored().id
        for method, path in (
            ("get", "/api/users"),
            ("get", "/api/users/stats"),
            ("patch", f"/api/users/{user_id}"),
            ("delete", f"/api/users/{user_id}"),
        ):
            response = getattr(client, method)(
                path, **({"json": {"extend_days": 7}} if method == "patch" else {})
            )
            assert response.status_code == 403, (method, path)
            assert response.json()["code"] == "auth.forbidden"

    def test_unauthenticated_callers_get_the_session_error(self, anon):
        assert anon.get("/api/users").status_code == 401
        assert anon.get("/api/users").json()["code"] == "auth.required"

    def test_management_surface_is_open_when_the_gate_is_disabled(self, client):
        # no password configured: the console is open and the local operator is
        # the implicit administrator
        assert client.get("/api/users").status_code == 200
        assert client.get("/api/users/stats").status_code == 200

    def test_list_search_filter_and_pagination(self, anon, admin):
        register()
        register("second", "second@other-corp.example")
        approve_stored()
        patch_stored("second", status="disabled")

        listing = admin.get("/api/users").json()
        assert listing["total"] == 2
        assert {row["username"] for row in listing["items"]} == {"qa-user", "second"}
        for row in listing["items"]:
            # neither a credential nor the provider's identifiers leave the backend
            assert not {"password_hash", "idp_subject", "idp_issuer"} & set(row)

        assert admin.get("/api/users?status=disabled").json()["total"] == 1
        assert admin.get("/api/users?status=active").json()["total"] == 1
        assert admin.get("/api/users?status=pending").json()["total"] == 0
        assert admin.get("/api/users?q=OTHER-CORP").json()["total"] == 1
        assert admin.get("/api/users?q=qa-").json()["items"][0]["username"] == "qa-user"

    def test_search_takes_what_was_typed_as_text_in_any_case(self, anon, admin):
        """An administrator types a name as they remember
        it. Case never matters, and `_` / `%` are characters of a name, not wildcards —
        `e2e_qa` does not find `e2e-qa-…`, nor `%` everybody."""
        register("e2e-qa-config", "e2e-qa-config@platform.invalid")
        register("e2e_qa_other", "other@acme.example")

        def found(q: str) -> list[str]:
            page = admin.get("/api/users", params={"q": q}).json()
            return sorted(item["username"] for item in page["items"])

        for typed in ("E2E-QA-CONFIG", "e2e-qa-config", "Qa-Conf", "  E2E-QA-CONFIG  "):
            assert found(typed) == ["e2e-qa-config"], typed
        assert found("PLATFORM.INVALID") == ["e2e-qa-config"]  # the address, too
        assert found("e2e_qa") == ["e2e_qa_other"]
        assert found("%") == []
        assert found("qa") == ["e2e-qa-config", "e2e_qa_other"]

        page = admin.get("/api/users?limit=1&offset=1").json()
        assert page["total"] == 2 and len(page["items"]) == 1

        assert admin.get("/api/users?status=bogus").status_code == 422

    def test_pending_accounts_show_up_in_the_approval_queue(self, anon, admin):
        register()
        queue = admin.get("/api/users?status=pending").json()
        assert queue["total"] == 1
        assert queue["items"][0]["state"] == "pending"
        assert queue["items"][0]["expires_at"] is None
        assert queue["items"][0]["days_remaining"] is None
        assert admin.get("/api/users/stats").json()["pending"] == 1

    def test_expired_accounts_show_up_in_the_expired_filter(self, anon, admin):
        register()
        patch_stored(status="active", expires_at=datetime.now(UTC) - timedelta(days=1))
        expired = admin.get("/api/users?status=expired").json()
        assert expired["total"] == 1
        assert expired["items"][0]["state"] == "expired"
        assert expired["items"][0]["days_remaining"] == 0
        assert admin.get("/api/users?status=active").json()["total"] == 0

    def test_stats_summarize_the_account_population(self, anon, admin):
        register()
        register("lapsed", "lapsed@other-corp.example")
        register("blocked-user", "blocked@third-corp.example")
        register("waiting", "waiting@fourth-corp.example")
        patch_stored("lapsed", status="active", expires_at=datetime.now(UTC) - timedelta(days=1))
        patch_stored("blocked-user", status="disabled")
        patch_stored(status="active", expires_at=datetime.now(UTC) + timedelta(days=2))

        stats = admin.get("/api/users/stats").json()
        assert stats["total"] == 4
        assert stats["pending"] == 1
        assert stats["active"] == 1
        assert stats["expired"] == 1
        assert stats["disabled"] == 1
        assert stats["expiring_soon"] == 1
        assert stats["registered_last_7d"] == 4
        assert stats["active_last_7d"] == 0
        assert stats["valid_days"] == 90
        assert len(stats["registrations"]) == 14
        assert stats["registrations"][-1]["count"] == 4
        assert {row["domain"] for row in stats["top_domains"]} == {
            "acme.example",
            "other-corp.example",
            "third-corp.example",
            "fourth-corp.example",
        }

    def test_an_account_without_a_mailbox_is_counted_under_no_domain(self, anon, admin):
        # opened without an address, the provider gives the account `<login name>@….invalid`
        # (a domain no mailbox can have): it is an account, and not one of a mail domain
        register()
        register("zhangsan", "zhangsan@platform.invalid")
        register("first-admin", "admin@platform.invalid")

        stats = admin.get("/api/users/stats").json()
        assert stats["total"] == 3
        assert stats["top_domains"] == [{"domain": "acme.example", "count": 1}]

    def test_extend_adds_to_the_remaining_validity(self, anon, admin):
        register()
        approve_stored()
        user_id = stored().id
        response = admin.patch(f"/api/users/{user_id}", json={"extend_days": 30})
        assert response.status_code == 200
        assert response.json()["days_remaining"] in (36, 37)

    def test_extend_revives_an_expired_account_from_now(self, anon, admin):
        register()
        patch_stored(status="active", expires_at=datetime.now(UTC) - timedelta(days=10))
        user_id = stored().id
        body = admin.patch(f"/api/users/{user_id}", json={"extend_days": 7}).json()
        assert body["state"] == "active"
        assert body["days_remaining"] in (6, 7)

    def test_absolute_expiry_and_never_expires(self, anon, admin):
        register()
        approve_stored()
        user_id = stored().id
        target = (datetime.now(UTC) + timedelta(days=90)).isoformat()
        assert admin.patch(
            f"/api/users/{user_id}", json={"expires_at": target}
        ).json()["days_remaining"] in (89, 90)

        never = admin.patch(f"/api/users/{user_id}", json={"expires_at": None}).json()
        assert never["expires_at"] is None
        assert never["days_remaining"] is None
        assert never["state"] == "active"

    def test_disable_enable_and_role_change(self, anon, admin, app):
        register()
        approve_stored()
        user_id = stored().id

        disabled = admin.patch(f"/api/users/{user_id}", json={"status": "disabled"})
        assert disabled.json()["state"] == "disabled"
        assert admin.patch(
            f"/api/users/{user_id}", json={"status": "active"}
        ).json()["state"] == "active"
        assert admin.patch(
            f"/api/users/{user_id}", json={"role": "admin"}
        ).json()["role"] == "admin"

        # a promoted member reaches the management surface with its own session
        promoted = TestClient(app)
        sign_in(promoted)
        assert promoted.get("/api/users").status_code == 200

        assert admin.patch(f"/api/users/{user_id}", json={"role": "root"}).status_code == 400
        assert (
            admin.patch(f"/api/users/{user_id}", json={"status": "sleepy"}).status_code == 400
        )

    def test_there_is_no_password_to_reset_and_no_lock_to_clear(self, admin):
        """Credentials are the identity provider's: the patch has no such fields, and
        an unknown field is 422 rather than a silent no-op."""
        user_id = register()
        for patch in ({"password": None}, {"password": "chosen-by-admin"}, {"unlock": True}):
            response = admin.patch(f"/api/users/{user_id}", json=patch)
            assert response.status_code == 422, patch
        assert "generated_password" not in admin.patch(
            f"/api/users/{user_id}", json={"status": "active"}
        ).json()

    def test_unknown_user_and_empty_patch(self, admin, anon):
        assert admin.get("/api/users/stats").status_code == 200
        assert admin.patch("/api/users/missing", json={"extend_days": 1}).status_code == 404
        assert admin.delete("/api/users/missing").status_code == 404

        register()
        user_id = stored().id
        assert admin.patch(f"/api/users/{user_id}", json={}).status_code == 422

    def test_delete_removes_the_account(self, anon, admin):
        register()
        user_id = stored().id
        res = admin.delete(f"/api/users/{user_id}")
        # (no identity provider is configured here: only the console account exists, and
        # the answer says so — tests/test_users_delete_identity.py has the two-sided delete)
        assert res.status_code == 200 and res.json() == {"ok": True, "identity": "unmanaged"}
        assert admin.get("/api/users").json()["total"] == 0
