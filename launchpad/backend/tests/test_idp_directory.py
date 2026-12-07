"""Disabling a person at the identity provider stops their console account and the `/v1`
keys they minted (`services/idp_directory.py`): what the console asks the provider's
directory, what each answer does, and that an answer it could not get changes nothing.
Contract: `docs/cn/interfaces/users-and-ownership.md` §9."""

import io
import json
import logging
import threading

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings, get_settings
from app.core.db import SessionLocal
from app.main import create_app
from app.models.ledger import ApiCredential
from app.routers import auth
from app.services import identity_provider, idp_directory
from app.services import users as users_service
from tests import accounts

ADMIN = {"username": "operator", "password": "s3cret-pass"}
FUNCTION = "acme-dev-idp-init"
PEER = ("127.0.0.1", 4321)


class Directory:
    """The identity stack's administration function, as the Lambda API presents it."""

    def __init__(self) -> None:
        self.people: dict[str, dict] = {}
        self.calls: list[dict] = []
        self.failure: Exception | None = None
        self.function_error: str | None = None
        self.raw: bytes | None = None

    def invoke(self, **kwargs):
        self.calls.append(kwargs)
        if self.failure is not None:
            raise self.failure
        if self.function_error:
            body = json.dumps({"errorMessage": "boom"}).encode()
            return {"FunctionError": self.function_error, "Payload": io.BytesIO(body)}
        if self.raw is not None:
            return {"Payload": io.BytesIO(self.raw)}
        email = json.loads(kwargs["Payload"])["email"]
        person = self.people.get(email)
        answer = {"email": email, "exists": person is not None, **(person or {})}
        return {"Payload": io.BytesIO(json.dumps(answer).encode())}

    def asked(self) -> list[str]:
        return [json.loads(call["Payload"])["email"] for call in self.calls]


def _settings(**overrides) -> Settings:
    values = {
        "auth_password": "s3cret-pass",
        "public_base_url": "https://console.test",
        "oidc_issuer": accounts.ISSUER,
        "oidc_client_secret": "client-secret",
        "oidc_directory_function": FUNCTION,
        **overrides,
    }
    return Settings(**values)


@pytest.fixture
def directory(monkeypatch) -> Directory:
    fake = Directory()
    monkeypatch.setattr(identity_provider, "_lambda_client", lambda: fake)
    return fake


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setenv("LAUNCHPAD_AUTH_USERNAME", ADMIN["username"])
    monkeypatch.setenv("LAUNCHPAD_AUTH_PASSWORD", ADMIN["password"])
    monkeypatch.setenv("LAUNCHPAD_PUBLIC_BASE_URL", "https://console.test")
    monkeypatch.setenv("LAUNCHPAD_OIDC_ISSUER", accounts.ISSUER)
    monkeypatch.setenv("LAUNCHPAD_OIDC_CLIENT_SECRET", "client-secret")
    monkeypatch.setenv("LAUNCHPAD_OIDC_DIRECTORY_FUNCTION", FUNCTION)
    get_settings.cache_clear()
    yield create_app()
    get_settings.cache_clear()


def _client(app) -> TestClient:
    # https: with a provider configured every cookie is Secure
    return TestClient(app, client=PEER, base_url="https://console.test")


def _member(app, name: str) -> tuple[str, TestClient, str]:
    """An approved member, its signed-in client and a `/v1` access credential of it."""
    client = _client(app)
    user_id = accounts.member(client, name)
    return user_id, client, accounts.api_credential(name)


def _v1(app, raw: str) -> int:
    with _client(app) as client:
        return client.get("/v1/agents", headers=accounts.bearer(raw)).status_code


def _status(user_id: str) -> str:
    db = SessionLocal()
    try:
        return users_service.get_user(db, user_id).status
    finally:
        db.close()


def _reconcile(user_id: str, directory: Directory, settings: Settings | None = None) -> bool:
    db = SessionLocal()
    try:
        user = users_service.get_user(db, user_id)
        return idp_directory.reconcile(db, user, settings or _settings(), client=directory)
    finally:
        db.close()


ENABLED = {"enabled": True, "emailVerified": True, "groups": [], "groupPaths": []}
DISABLED = {**ENABLED, "enabled": False}


# ─── what is asked ─────────────────────────────────────────────────────────────


def test_the_question_is_get_user_by_email_to_the_configured_function(directory):
    directory.people["ada@example.com"] = ENABLED
    standing = idp_directory.lookup("ada@example.com", _settings(), client=directory)
    # (the person's groups come with the same answer: `tests/test_provider_roles.py`)
    assert standing == idp_directory.Standing(
        exists=True, enabled=True, groups=frozenset(), group_names=frozenset())
    # A function that reports names only (an older one) says nothing about groups: names cannot
    # tell a top-level group from a nested one of the same name.
    directory.people["old@example.com"] = {
        "enabled": True, "emailVerified": True, "groups": ["launchpad-admins"]}
    assert idp_directory.lookup("old@example.com", _settings(), client=directory).groups is None
    directory.calls.pop()
    (call,) = directory.calls
    assert call["FunctionName"] == FUNCTION
    assert call["InvocationType"] == "RequestResponse"  # the answer is needed
    assert json.loads(call["Payload"]) == {"action": "get-user", "email": "ada@example.com"}


def test_the_client_is_bounded_and_makes_one_attempt():
    config = identity_provider._CLIENT_CONFIG
    assert config.connect_timeout <= 5 and config.read_timeout <= 30
    assert config.retries == {"total_max_attempts": 1}


@pytest.mark.parametrize(
    "overrides", [{"oidc_directory_function": ""}, {"oidc_issuer": "", "oidc_client_secret": ""}]
)
def test_nothing_is_asked_unless_the_sign_in_and_the_function_are_both_configured(
    directory, overrides
):
    settings = _settings(**overrides)
    assert not idp_directory.configured(settings)
    assert idp_directory.lookup("ada@example.com", settings, client=directory) is None
    assert idp_directory.reconcile_all(settings, client=directory) == 0
    assert idp_directory.reconcile_in_background("u", settings) is False
    assert idp_directory.DirectoryWatch().start(settings) is False
    assert directory.calls == []


@pytest.mark.parametrize(
    ("person", "expected"),
    [
        (ENABLED, (True, True)),
        (DISABLED, (True, False)),
        (None, (False, False)),
    ],
)
def test_the_three_answers(directory, person, expected):
    if person is not None:
        directory.people["ada@example.com"] = person
    standing = idp_directory.lookup("ada@example.com", _settings(), client=directory)
    assert (standing.exists, standing.enabled) == expected
    assert standing.may_sign_in is (expected == (True, True))


def _broken(directory: Directory, how: str) -> None:
    if how == "the call fails":
        directory.failure = RuntimeError("AccessDeniedException")
    elif how == "the function fails":
        directory.function_error = "Unhandled"
    elif how == "not json":
        directory.raw = b"<html>"
    elif how == "no exists":
        directory.raw = b'{"email": "ada@example.com", "enabled": false}'
    elif how == "exists is not a boolean":
        directory.raw = b'{"exists": "no", "enabled": false}'
    elif how == "enabled is not a boolean":
        directory.raw = b'{"exists": true, "enabled": 0}'
    elif how == "not an object":
        directory.raw = b"[]"


BROKEN = [
    "the call fails", "the function fails", "not json", "no exists",
    "exists is not a boolean", "enabled is not a boolean", "not an object",
]


@pytest.mark.parametrize("how", BROKEN)
def test_an_answer_that_could_not_be_had_is_not_an_answer(directory, how, caplog):
    _broken(directory, how)
    with caplog.at_level(logging.WARNING, logger="launchpad.oidc"):
        assert idp_directory.lookup("ada@example.com", _settings(), client=directory) is None
    assert "not learned" in caplog.text
    assert "ada@example.com" not in caplog.text  # the journal names no person


# ─── what each answer does ─────────────────────────────────────────────────────


def test_a_person_disabled_at_the_provider_loses_the_account_the_sessions_and_the_credentials(
    app, directory
):
    """What the person calls the API with must not keep working for as long as the account's
    own validity lasts: an access credential ends with the account's sessions."""
    user_id, ada, key = _member(app, "ada")
    bob_id, bob, bob_key = _member(app, "bob")
    directory.people = {accounts.email_of("ada"): DISABLED, accounts.email_of("bob"): ENABLED}
    assert _v1(app, key) == 200 and ada.get("/api/agents").status_code == 200

    assert _reconcile(user_id, directory) is True

    assert _status(user_id) == users_service.STATUS_DISABLED
    # the credential's row is gone in the same transaction — before anyone uses it
    # (a use would also catch it, but the API access page must not wait for one)
    db = SessionLocal()
    try:
        assert db.query(ApiCredential).filter(ApiCredential.user_id == user_id).count() == 0
        assert db.query(ApiCredential).filter(ApiCredential.user_id == bob_id).count() == 1
    finally:
        db.close()
    assert _v1(app, key) == 401
    assert ada.get("/api/agents").status_code == 401
    # nobody else is touched
    assert _reconcile(bob_id, directory) is False
    assert _status(bob_id) == users_service.STATUS_ACTIVE
    assert _v1(app, bob_key) == 200 and bob.get("/api/agents").status_code == 200


def test_a_person_deleted_at_the_provider_is_treated_as_disabled(app, directory, caplog):
    user_id, _ada, key = _member(app, "ada")
    with caplog.at_level(logging.WARNING, logger="launchpad.auth"):
        assert _reconcile(user_id, directory) is True
    assert _status(user_id) == users_service.STATUS_DISABLED and _v1(app, key) == 401
    assert "no longer exists at the identity provider" in caplog.text


def test_an_account_opened_again_under_the_same_email_is_another_person(app, directory):
    """Deleted and re-created at the provider: the e-mail answers "enabled" again, but the
    subject the console account is keyed by is gone. Applies when the directory reports
    the account id."""
    user_id, _ada, key = _member(app, "ada")
    email = accounts.email_of("ada")
    directory.people[email] = {**ENABLED, "id": accounts.subject_of("ada")}
    assert _reconcile(user_id, directory) is False and _v1(app, key) == 200
    directory.people[email] = {**ENABLED, "id": "another-subject"}
    assert _reconcile(user_id, directory) is True
    assert _status(user_id) == users_service.STATUS_DISABLED and _v1(app, key) == 401


@pytest.mark.parametrize("how", BROKEN)
def test_an_outage_of_the_directory_disables_nobody(app, directory, how):
    user_id, ada, key = _member(app, "ada")
    _broken(directory, how)
    assert _reconcile(user_id, directory) is False
    assert _status(user_id) == users_service.STATUS_ACTIVE
    assert _v1(app, key) == 200 and ada.get("/api/agents").status_code == 200


def test_coming_back_at_the_provider_does_not_bring_the_account_or_the_credentials_back(
    app, directory
):
    user_id, _ada, key = _member(app, "ada")
    email = accounts.email_of("ada")
    directory.people[email] = DISABLED
    assert _reconcile(user_id, directory) is True
    directory.people[email] = ENABLED
    calls = len(directory.calls)
    assert _reconcile(user_id, directory) is False
    assert len(directory.calls) == calls  # a disabled account is not even asked about
    assert _status(user_id) == users_service.STATUS_DISABLED and _v1(app, key) == 401


def test_an_administrator_bringing_the_account_back_revives_no_session_and_no_credential(
    app, directory
):
    """The sessions are ENDED, not merely unusable while the account is disabled: a cookie
    from before must stay dead when an administrator enables the account again."""
    user_id, ada, key = _member(app, "ada")
    directory.people[accounts.email_of("ada")] = DISABLED
    assert _reconcile(user_id, directory) is True
    with _client(app) as builtin:
        assert builtin.post("/api/auth/login", json=ADMIN).status_code == 200
        enabled = builtin.patch(f"/api/users/{user_id}", json={"status": "active"})
        assert enabled.status_code == 200, enabled.text
    assert _status(user_id) == users_service.STATUS_ACTIVE
    assert ada.get("/api/agents").status_code == 401
    assert _v1(app, key) == 401


def test_the_last_administrator_is_not_exempt(app, directory):
    """The last-admin guard protects administrators from their own mistakes in the Users
    console. The provider withdrawing a person is not such a mistake, and the built-in
    administrator remains."""
    user_id, ada, _key = _member(app, "ada")
    db = SessionLocal()
    try:
        users_service.get_user(db, user_id).role = auth.ROLE_ADMIN
        db.commit()
    finally:
        db.close()
    directory.people[accounts.email_of("ada")] = DISABLED
    assert _reconcile(user_id, directory) is True
    assert _status(user_id) == users_service.STATUS_DISABLED
    with _client(app) as builtin:
        assert builtin.post("/api/auth/login", json=ADMIN).status_code == 200
        assert builtin.get("/api/users").status_code == 200


# ─── when it is asked ──────────────────────────────────────────────────────────


def test_the_periodic_pass_asks_about_every_account_that_is_not_disabled(app, directory):
    ada_id, _a, ada_key = _member(app, "ada")
    bob_id, _b, bob_key = _member(app, "bob")
    carol_id, _c, _k = _member(app, "carol")
    accounts.first_sign_in("dave")  # still waiting for approval: asked about too
    db = SessionLocal()
    try:
        users_service.disable_for_provider(db, users_service.get_user(db, carol_id), "test")
    finally:
        db.close()
    directory.people = {
        accounts.email_of("ada"): DISABLED,
        accounts.email_of("bob"): ENABLED,
        accounts.email_of("dave"): ENABLED,
    }
    assert idp_directory.reconcile_all(_settings(), client=directory) == 1
    assert sorted(directory.asked()) == sorted(
        accounts.email_of(name) for name in ("ada", "bob", "dave")
    )
    assert _status(ada_id) == users_service.STATUS_DISABLED and _v1(app, ada_key) == 401
    assert _status(bob_id) == users_service.STATUS_ACTIVE and _v1(app, bob_key) == 200


def test_the_watch_runs_the_pass_every_interval_and_outlives_a_bad_one(monkeypatch):
    passes = threading.Semaphore(0)
    outcomes = iter([RuntimeError("ledger locked"), 0, 2])

    def one_pass() -> int:
        passes.release()
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(idp_directory, "reconcile_all", one_pass)
    watch = idp_directory.DirectoryWatch()
    try:
        assert watch._thread is None
        watch._stop.clear()
        thread = threading.Thread(target=watch._run, args=(0.01,), daemon=True)
        thread.start()
        for _ in range(3):  # the first one raised; the watch went on
            assert passes.acquire(timeout=5)
    finally:
        watch.stop()
    thread.join(5)
    assert not thread.is_alive()


def test_the_watch_waits_one_interval_before_its_first_pass(monkeypatch):
    asked = threading.Event()
    monkeypatch.setattr(idp_directory, "reconcile_all", lambda: asked.set() or 0)
    watch = idp_directory.DirectoryWatch()
    assert watch.start(_settings(oidc_directory_check_seconds=3600)) is True
    try:
        assert watch.start(_settings()) is False  # one watch per process
        assert watch._thread.daemon
        assert not asked.wait(0.2)  # a restart is not a reason to ask about everyone
    finally:
        watch.stop()


def test_the_interval_defaults_to_fifteen_minutes_and_is_bounded():
    assert Settings().oidc_directory_check_seconds == 900
    assert Settings().oidc_directory_function == ""
    for value in (59, 86401):
        with pytest.raises(ValueError):
            Settings(oidc_directory_check_seconds=value)
    assert Settings(oidc_directory_check_seconds=60).oidc_directory_check_seconds == 60


def test_the_hub_starts_the_watch_with_its_other_background_work(monkeypatch, app):
    started = []
    monkeypatch.setattr(idp_directory.watch, "start", lambda settings: started.append(settings))
    with TestClient(create_app(resume_jobs=True)):
        pass
    assert [s.oidc_directory_function for s in started] == [FUNCTION]
