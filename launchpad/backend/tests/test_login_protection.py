"""Protection of the one local sign-in — the built-in administrator's: no per-name lock
(it is the break-glass credential), the per-peer window of failed attempts that is checked
BEFORE the password, the 429 envelope, the production rule for the password itself, no
enumeration of `users` accounts, the session cookie's flags and lifetime, and the session
epoch. Contract: `docs/cn/interfaces/users-and-ownership.md` §9."""

import logging
import time

import pytest
from fastapi.testclient import TestClient

from app.core.config import BUILTIN_ADMIN_USERNAME, Settings, get_settings
from app.core.db import SessionLocal
from app.main import _assert_production_is_authenticated, create_app
from app.routers import auth
from app.services import login_guard
from app.services import users as users_service
from tests import accounts

ADMIN = {"username": "operator", "password": "s3cret-pass"}
MEMBER = "qa-user"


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


def login(client: TestClient, username: str, password: str):
    return client.post("/api/auth/login", json={"username": username, "password": password})


def fail(client: TestClient, username: str, times: int) -> list[int]:
    return [login(client, username, "definitely-wrong-pass").status_code for _ in range(times)]


# --- no per-name lock ----------------------------------------------------------------


class TestNoLock:
    def test_wrong_passwords_for_the_admins_name_lock_no_name(self, app, monkeypatch):
        """There is no per-NAME lock: wrong passwords for the administrator's name from one
        address never keep the administrator out from another. (What an address can do to
        itself is the peer window below.)"""
        monkeypatch.setenv("LAUNCHPAD_AUTH_LOGIN_IP_LIMIT", "3")
        get_settings.cache_clear()
        with (
            TestClient(app, client=("198.51.100.7", 1111)) as attacker,
            TestClient(app, client=("10.0.0.2", 2222)) as operator,
        ):
            assert fail(attacker, ADMIN["username"], 12) == [401] * 3 + [429] * 9
            assert login(operator, **ADMIN).status_code == 200

    def test_no_name_is_ever_locked(self, anon):
        assert fail(anon, "someone-else", 12) == [401] * 12
        assert "auth.locked" not in {
            login(anon, "someone-else", "definitely-wrong-pass").json()["code"]
        }

    def test_the_users_payload_carries_no_lockout_state(self, admin):
        accounts.first_sign_in(MEMBER)
        fail(admin, MEMBER, 6)
        assert login(admin, **ADMIN).status_code == 200
        row = admin.get("/api/users").json()["items"][0]
        assert "failed_logins" not in row and "locked_until" not in row


# --- no enumeration -------------------------------------------------------------------


class TestNoEnumeration:
    def test_every_wrong_sign_in_is_the_same_401(self, anon):
        """The built-in admin's name with a wrong password, a name nobody has, and the
        name of a real `users` account (pending, active or disabled — the local form
        knows none of them) are indistinguishable."""
        accounts.first_sign_in("pending-user")
        with TestClient(anon.app) as other:
            accounts.member(other, "active-user")
        answers = {
            (response.status_code, response.text)
            for response in (
                login(anon, ADMIN["username"], "definitely-wrong-pass"),
                login(anon, "nobody-at-all", "definitely-wrong-pass"),
                login(anon, "pending-user", "definitely-wrong-pass"),
                login(anon, "active-user", "definitely-wrong-pass"),
                login(anon, "active-user", ADMIN["password"]),
            )
        }
        assert len(answers) == 1
        status, _ = answers.pop()
        assert status == 401

    def test_the_local_sign_in_never_reads_the_users_table(self, anon, monkeypatch):
        def explode(*args, **kwargs):
            raise AssertionError("the local sign-in touched the users table")

        for name in ("find_by_username", "find_by_email", "find_by_identity"):
            monkeypatch.setattr(users_service, name, explode)
        assert login(anon, "qa-user", "definitely-wrong-pass").status_code == 401
        assert login(anon, **ADMIN).status_code == 200


# --- per-peer window -----------------------------------------------------------------


class TestPeerWindow:
    def test_failures_from_one_peer_trip_the_window_across_names(self, monkeypatch, app):
        monkeypatch.setenv("LAUNCHPAD_AUTH_LOGIN_IP_LIMIT", "6")
        monkeypatch.setenv("LAUNCHPAD_AUTH_LOGIN_IP_WINDOW_SECONDS", "300")
        get_settings.cache_clear()
        with TestClient(app) as client:
            codes = [fail(client, f"user-{i}", 1)[0] for i in range(6)]
            assert codes == [401] * 6
            limited = login(client, "user-7", "definitely-wrong-pass")
            assert limited.status_code == 429
            body = limited.json()
            assert body["code"] == "auth.rate_limited"
            assert 1 <= body["detail"]["retry_after"] <= 300
            assert limited.headers["Retry-After"] == str(body["detail"]["retry_after"])
            # the window is consulted BEFORE the password: a tripped source learns nothing
            # more, not even with the correct one (300 wrong passwords,
            # then the right one, must not sign in)
            right = login(client, **ADMIN)
            assert right.status_code == 429 and right.json()["code"] == "auth.rate_limited"
            assert auth.COOKIE_NAME not in right.headers.get("set-cookie", "")
            assert login(client, ADMIN["username"], "definitely-wrong-pass").status_code == 429

    def test_a_tripped_window_does_no_credential_work_and_counts_nothing(
        self, monkeypatch, app
    ):
        """While tripped, the password is not compared at all and the refused attempts do
        not extend the wait: the source is admitted again when the window slides."""
        monkeypatch.setenv("LAUNCHPAD_AUTH_LOGIN_IP_LIMIT", "3")
        get_settings.cache_clear()
        with TestClient(app) as client:
            assert fail(client, "user", 3) == [401] * 3
            compared = []
            real = auth.hmac.compare_digest
            monkeypatch.setattr(
                auth.hmac, "compare_digest", lambda a, b: compared.append(1) or real(a, b)
            )
            assert fail(client, "user", 5) == [429] * 5
            assert login(client, **ADMIN).status_code == 429
            assert compared == []
            settings = get_settings()
            assert login_guard.login_peers.count("testclient", 300.0) == 3
            # the three failures age out; nothing recorded since keeps the source out
            login_guard.login_peers._events["testclient"] = type(
                login_guard.login_peers._events["testclient"]
            )(time.time() - settings.auth_login_ip_window_seconds - 1 for _ in range(3))
            assert login(client, **ADMIN).status_code == 200

    def test_the_default_window_is_twenty_failures_in_five_minutes(self, anon):
        assert fail(anon, "user", 21) == [401] * 20 + [429]
        assert login(anon, **ADMIN).status_code == 429

    def test_successful_sign_ins_never_count(self, monkeypatch, app):
        monkeypatch.setenv("LAUNCHPAD_AUTH_LOGIN_IP_LIMIT", "3")
        get_settings.cache_clear()
        with TestClient(app) as client:
            for _ in range(5):
                assert login(client, **ADMIN).status_code == 200
                client.cookies.clear()

    def test_a_limit_of_zero_disables_the_window(self, monkeypatch, app):
        monkeypatch.setenv("LAUNCHPAD_AUTH_LOGIN_IP_LIMIT", "0")
        get_settings.cache_clear()
        with TestClient(app) as client:
            assert fail(client, "user", 30) == [401] * 30

    def test_peers_do_not_share_a_window(self, monkeypatch, app):
        monkeypatch.setenv("LAUNCHPAD_AUTH_LOGIN_IP_LIMIT", "2")
        get_settings.cache_clear()
        with (
            TestClient(app, client=("10.0.0.1", 1111)) as first,
            TestClient(app, client=("10.0.0.2", 2222)) as second,
        ):
            assert fail(first, "user", 3) == [401, 401, 429]
            assert fail(second, "user", 1) == [401]

    def test_window_slides(self):
        window = login_guard.SlidingWindow()
        for i in range(3):
            window.record("peer", 3, 300.0, now=1000.0 + i)
        assert window.retry_after("peer", 3, 300.0, now=1003.0) == 297
        assert window.retry_after("peer", 3, 300.0, now=1300.5) == 0  # oldest aged out
        assert window.retry_after("peer", 0, 300.0, now=1003.0) == 0  # limit 0 = disabled

    def test_peer_trip_is_journaled_once_without_password_material(
        self, anon, monkeypatch, caplog
    ):
        monkeypatch.setenv("LAUNCHPAD_AUTH_LOGIN_IP_LIMIT", "3")
        get_settings.cache_clear()
        with caplog.at_level(logging.WARNING, logger="launchpad.auth"):
            fail(anon, "user", 5)
        trips = [r for r in caplog.records if "login rate limit" in r.getMessage()]
        assert len(trips) == 1
        assert "peer=testclient" in trips[0].getMessage()
        assert "definitely-wrong-pass" not in caplog.text


# --- the password itself --------------------------------------------------------------


class TestProductionPasswordRule:
    """The administrator's sign-in is on the internet (the NLB). In production the process
    refuses to start with a password that is not a generated secret."""

    @pytest.mark.parametrize(
        ("password", "why"),
        [
            ("s3cret-pass", "fewer than 20 characters"),
            ("Tr0ub4dor&3-horse!x", "fewer than 20 characters"),  # 19
            ("abababababababababababab", "fewer than 8 different characters"),
            ("12345678901234567890", "only one kind of character"),
            ("correcthorsebatterystaple", "only one kind of character"),
            ("local-admin-console-2026-go", "contains the administrator's user name"),
            ("xx-LOCAL-ADMIN-yy-0123456789", "contains the administrator's user name"),
        ],
    )
    def test_a_weak_password_keeps_a_production_process_from_starting(self, password, why):
        settings = Settings(
            run_mode="prod", auth_username=BUILTIN_ADMIN_USERNAME, auth_password=password)
        with pytest.raises(RuntimeError, match="too weak for production") as refused:
            _assert_production_is_authenticated(settings)
        assert why in str(refused.value)
        # the message goes to the journal: it never repeats the secret (a `Settings`
        # validator would — a validation error prints its input)
        assert password not in str(refused.value)
        assert password not in repr(refused.value)

    @pytest.mark.parametrize(
        "password",
        [
            accounts.PROD_ADMIN_PASSWORD,
            "Tr0ub4dor&3-horse!xy",  # exactly 20
            "kq7rj2mfx9wt4hbzn6ucy3dsa8ve",  # two kinds: lower-case letters and digits
            "abcdefgh" + "h" * 11 + "1",  # exactly 8 different characters
        ],
    )
    def test_a_generated_password_starts(self, password):
        _assert_production_is_authenticated(Settings(
            run_mode="prod", auth_username=BUILTIN_ADMIN_USERNAME, auth_password=password))

    def test_the_rule_is_productions_only(self):
        # a developer's laptop and this suite keep their short passwords
        _assert_production_is_authenticated(Settings(run_mode="dev", auth_password="s3cret-pass"))

    def test_an_open_console_switch_does_not_excuse_a_weak_password(self):
        settings = Settings(run_mode="prod", allow_open_console=True, auth_password="s3cret-pass")
        with pytest.raises(RuntimeError, match="too weak for production"):
            _assert_production_is_authenticated(settings)

    def test_the_app_does_not_build_in_production_with_a_weak_password(self, monkeypatch):
        monkeypatch.setenv("LAUNCHPAD_RUN_MODE", "prod")
        monkeypatch.setenv("LAUNCHPAD_AUTH_PASSWORD", "s3cret-pass")
        get_settings.cache_clear()
        try:
            with pytest.raises(RuntimeError, match="too weak for production") as refused:
                create_app()
            assert "s3cret-pass" not in str(refused.value)
        finally:
            get_settings.cache_clear()


# --- session cookie ------------------------------------------------------------------


class TestSessionCookie:
    def test_cookie_flags_and_configurable_absolute_ttl(self, monkeypatch, app):
        monkeypatch.setenv("LAUNCHPAD_AUTH_SESSION_TTL_SECONDS", "900")
        get_settings.cache_clear()
        with TestClient(app) as client:
            response = login(client, **ADMIN)
            assert response.status_code == 200
            header = response.headers["set-cookie"].lower()
            assert f"{auth.COOKIE_NAME}=" in header
            assert "httponly" in header
            assert "samesite=lax" in header
            assert "max-age=900" in header
            assert "secure" not in header  # dev mode over plain HTTP: see cookie_secure()
            assert auth.session_ttl_seconds(get_settings()) == 900

    def test_the_cookie_is_scoped_to_the_api(self, anon):
        """A cookie is scoped by host and path, not by port: with `/` it would also be
        sent to whatever else answers on this host — the identity provider on another
        port or under `/idp`. Only `/api` ever needs it."""
        header = login(anon, **ADMIN).headers["set-cookie"]
        assert "Path=/api;" in header + ";"
        cleared = anon.post("/api/auth/logout").headers["set-cookie"]
        assert "Path=/api;" in cleared + ";" and f'{auth.COOKIE_NAME}=""' in cleared

    def test_prod_mode_adds_secure(self, monkeypatch, app):
        monkeypatch.setenv("LAUNCHPAD_RUN_MODE", "prod")
        monkeypatch.setenv("LAUNCHPAD_AUTH_USERNAME", BUILTIN_ADMIN_USERNAME)
        monkeypatch.setenv("LAUNCHPAD_AUTH_PASSWORD", accounts.PROD_ADMIN_PASSWORD)
        get_settings.cache_clear()
        with TestClient(app) as client:
            header = login(
                client, BUILTIN_ADMIN_USERNAME, accounts.PROD_ADMIN_PASSWORD
            ).headers["set-cookie"].lower()
            assert "secure" in header and "httponly" in header and "samesite=lax" in header

    def test_default_ttl_is_eight_hours_and_cannot_be_raised(self, monkeypatch):
        assert Settings().auth_session_ttl_seconds == auth.SESSION_TTL_SECONDS == 8 * 3600
        monkeypatch.setenv("LAUNCHPAD_AUTH_SESSION_TTL_SECONDS", str(12 * 3600))
        with pytest.raises(ValueError):
            Settings()

    def test_a_session_ends_when_its_signed_expiry_passes(self, monkeypatch, app):
        monkeypatch.setenv("LAUNCHPAD_AUTH_SESSION_TTL_SECONDS", "60")
        get_settings.cache_clear()
        with TestClient(app) as client:
            assert login(client, **ADMIN).status_code == 200
            assert client.get("/api/users").status_code == 200
            real = time.time
            monkeypatch.setattr(time, "time", lambda: real() + 61)
            assert client.get("/api/users").status_code == 401


# --- defaults ------------------------------------------------------------------------


def test_defaults_match_the_documented_contract():
    settings = Settings()
    assert settings.auth_login_ip_limit == 20
    assert settings.auth_login_ip_window_seconds == 300
    assert settings.auth_api_credential_ip_limit == 20
    assert settings.auth_api_credential_ip_window_seconds == 300
    assert settings.auth_account_valid_days == 90


def test_guard_memory_is_bounded(monkeypatch):
    monkeypatch.setattr(login_guard, "_MAX_TRACKED", 50)
    for i in range(200):
        login_guard.login_peers.record(f"10.0.0.{i}", 20, 300.0, now=1000.0 + i)
    assert len(login_guard.login_peers._events) <= 50


def test_reset_forgets_both_windows():
    settings = Settings(auth_login_ip_limit=1, auth_api_credential_ip_limit=1)
    login_guard.record_login_failure("peer", settings)
    login_guard.record_api_credential_failure("peer", settings)
    assert login_guard.login_retry_after("peer", settings) > 0
    assert login_guard.api_credential_retry_after("peer", settings) > 0
    login_guard.reset()
    assert login_guard.login_retry_after("peer", settings) == 0
    assert login_guard.api_credential_retry_after("peer", settings) == 0


# --- session epoch: ending every session of an account at once ------------------------


class TestSessionEpoch:
    def test_unrelated_patches_keep_the_session(self, admin):
        with TestClient(admin.app) as member:
            user_id = accounts.member(member, MEMBER)
            for patch in ({"extend_days": 3}, {"permissions": None}, {"role": "admin"}):
                assert admin.patch(f"/api/users/{user_id}", json=patch).status_code == 200
            assert member.get("/api/auth/status").json()["authenticated"] is True

    def test_disabling_an_account_ends_every_session_for_good(self, admin):
        with TestClient(admin.app) as member_a, TestClient(admin.app) as member_b:
            user_id = accounts.member(member_a, MEMBER)
            accounts.sign_in(member_b, MEMBER)
            for status in ("disabled", "active"):
                patched = admin.patch(f"/api/users/{user_id}", json={"status": status})
                assert patched.status_code == 200
            for stale in (member_a, member_b):
                assert stale.get("/api/auth/status").json()["authenticated"] is False
                assert stale.get("/api/agents").status_code == 401
            accounts.sign_in(member_a, MEMBER)
            assert member_a.get("/api/auth/status").json()["authenticated"] is True

    def test_epoch_is_in_the_cookie_and_a_stale_one_is_refused(self, admin):
        user_id = accounts.first_sign_in(MEMBER)
        accounts.approve(MEMBER)
        db = SessionLocal()
        try:
            user = users_service.get_user(db, user_id)
            assert user.session_epoch == 0
            stale = auth._issue(user.username, int(time.time()) + 600, user_id=user.id, epoch="0")
            fresh = auth._issue(user.username, int(time.time()) + 600, user_id=user.id, epoch="1")
            user.session_epoch = 1
            db.commit()
        finally:
            db.close()
        with TestClient(admin.app) as client:
            client.cookies.set(auth.COOKIE_NAME, stale)
            assert client.get("/api/agents").status_code == 401
            client.cookies.set(auth.COOKIE_NAME, fresh)
            assert client.get("/api/auth/status").json()["authenticated"] is True
