"""`/v1` with a person's access credential: the call is that person's — the agents they
see, a chat session of theirs, the user principal, and on an Agent's call to COA their own
token, traded for the CREDENTIAL's kept sign-in (`routers/public_api.py`,
`services/coa_delegation.py`; contract `docs/cn/interfaces/coa-delegation.md`)."""

from __future__ import annotations

import logging

import pytest

from app.core.config import get_settings
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.models.ledger import ChatSession, User, Workspace
from app.policy.contracts import codec
from app.services import coa_delegation, login_guard
from app.services.policy_entities import Principal
from tests.api_access.conftest import (
    ADA,
    BOB,
    bearer,
    console,
    console_credential,
    credentials,
    kept_token,
    me,
    paired,
    signed_in,
)
from tests.coa_delegation.conftest import (
    BUCKET,
    GATEWAY_URL,
    GW,
    SESSION,
    at_gateway,
    make_agent,
    oidc_rows,
    why_of,
)
from tests.coa_delegation.test_turn import claims_of
from tests.conftest import set_default_resources


@pytest.fixture
def bootstrapped(app, attached):
    """The environment's gateway, with its interceptor attached: where a person's token is
    sealed for (``attached`` is the fake bucket that holds its seal key)."""
    set_default_resources({"gateway_url": GATEWAY_URL, "gateway_id": GW,
                           "artifacts_bucket": BUCKET})
    return attached


def invoke(program, token: str, agent, **body):
    return program.post(f"/v1/agents/{agent.id}/invoke", headers=bearer(token),
                        json={"prompt": "hi", "session_id": SESSION, **body})


# ─── who the caller is ─────────────────────────────────────────────────────────


def test_the_credential_is_read_from_the_authorization_header_only(browser, provider, admin,
                                                                   program):
    signed_in(browser, provider, admin)
    token = console_credential(browser, provider)["token"]
    assert program.get("/v1/agents", headers=bearer(token)).status_code == 200
    lower = {"Authorization": f"bearer {token}"}          # the scheme is case-insensitive
    assert program.get("/v1/agents", headers=lower).status_code == 200
    for headers in ({"X-Api-Key": token}, {"Authorization": token},
                    {"Authorization": f"Basic {token}"}, {"Cookie": f"launchpad_session={token}"}):
        answer = program.get("/v1/agents", headers=headers)
        assert answer.status_code == 401, headers
    assert program.get(f"/v1/agents?access_token={token}").status_code == 401


def test_a_turn_is_the_persons_own(browser, provider, admin, program, data, carrier_on,
                                   bootstrapped):
    ada = signed_in(browser, provider, admin)
    got = paired(program, browser, provider)
    agent = make_agent()
    answer = invoke(program, got["access_token"], agent)
    assert answer.status_code == 200, answer.text
    # COA gets Ada's own token — sealed for the gateway, never in the Runtime request — and
    # is told which entrance the turn came through
    assert data.coa() is None
    meta = at_gateway(data, agent, bootstrapped, carrier_on)
    assert claims_of(provider, meta["coa/user-token"])["sub"] == ADA["sub"]
    caller = meta["coa/caller-ref"]
    assert caller["userSub"] == ADA["sub"] and caller["entry"] == "api"
    assert "noUserReason" not in caller
    # the hub's own principal token: the user, through the public API
    _header, claims = codec.decode_unverified(data.payloads()[-1]["launchpad"]["principal"])
    assert claims["ch"] == "v1" and claims["p"]["kind"] == "user" and claims["p"]["id"] == "ada"
    # the chat session is hers, marked as an API turn
    db = SessionLocal()
    try:
        session = db.query(ChatSession).one()
        assert session.created_by == ada.id and session.created_by_name == "ada"
        assert session.source == "public_api"
    finally:
        db.close()


def test_the_token_is_traded_for_the_credentials_own_sign_in(browser, provider, admin, program,
                                                             data, carrier_on, bootstrapped):
    """Never for a console sign-in of the same account: the console's kept token is not
    touched by a `/v1` turn, and the credential's is replaced by the one the trade returned
    (which is also what keeps it alive at the provider)."""
    ada = signed_in(browser, provider, admin)
    token = console_credential(browser, provider)["token"]
    (row,) = credentials(ada.id)
    before, web_before = kept_token(row), [r.refresh_token for r in oidc_rows(ada.id)]
    provider.refreshes.clear()
    assert invoke(program, token, make_agent()).status_code == 200
    assert [form["refresh_token"] for form in provider.refreshes] == [before]
    (after,) = credentials(ada.id)
    assert kept_token(after) not in (None, before)
    assert after.refreshed_at >= row.refreshed_at
    assert [r.refresh_token for r in oidc_rows(ada.id)] == web_before


def test_a_credential_works_without_any_console_session(app, provider, admin, program, data,
                                                        carrier_on, bootstrapped):
    """The console sign-in it was confirmed from is long gone (its eight hours ran out):
    the turn still carries the person's token."""
    with console(app) as hers:
        ada = signed_in(hers, provider, admin)
        token = console_credential(hers, provider)["token"]
    db = SessionLocal()
    try:
        from app.services import users as users_service

        for row in db.query(users_service.OidcSession).all():
            row.expires_at = users_service.datetime(2020, 1, 1, tzinfo=users_service.UTC)
        db.commit()
        users_service.purge_oidc_sessions(db)
        db.commit()
    finally:
        db.close()
    assert oidc_rows(ada.id) == []
    agent = make_agent()
    assert invoke(program, token, agent).status_code == 200
    sealed = at_gateway(data, agent, bootstrapped, carrier_on)["coa/user-token"]
    assert claims_of(provider, sealed)["sub"] == ADA["sub"]


def test_the_provider_turning_the_credential_away_is_401_and_ends_only_it(
        app, provider, admin, program, data, carrier_on, bootstrapped):
    """A refusal is never traded for the service identity. Unlike a console
    turn's, it does not end the account's console sessions — one credential that ran out
    at the provider says nothing about them."""
    with console(app) as hers:
        ada = signed_in(hers, provider, admin)
        first = console_credential(hers, provider, name="one")
        second = console_credential(hers, provider, name="two")
        doomed = next(row for row in credentials(ada.id) if row.id == first["id"])
        provider._refresh.pop(kept_token(doomed))          # noqa: SLF001 — over at the provider
        answer = invoke(program, first["token"], make_agent())
        assert answer.status_code == 401 and answer.json()["code"] == "auth.sign_in_again"
        assert data.calls == []                              # no Runtime call, no fallback
        assert [row.id for row in credentials(ada.id)] == [second["id"]]
        assert me(program, first["token"]).status_code == 401
        assert me(program, second["token"]).status_code == 200
        assert hers.get("/api/auth/status").json()["authenticated"] is True
        assert len(oidc_rows(ada.id)) == 1


def test_a_long_turn_is_renewed_from_the_same_credential(browser, provider, admin):
    ada = signed_in(browser, provider, admin)
    console_credential(browser, provider)
    (row,) = credentials(ada.id)
    # the turn's delegation as `for_turn` leaves it: the token, to be sealed for a gateway
    delegation = coa_delegation.Delegation(
        caller={}, tools="coa___", gateway=GATEWAY_URL, token="t", user_id=ada.id,
        credential=row.id, expires_in=900, seal=object())
    provider.refreshes.clear()
    renewed = delegation.refreshed()  # what each renewal of the principal token seals
    assert renewed.token not in (None, "t") and renewed.expires_in == 900
    assert [form["refresh_token"] for form in provider.refreshes] == [kept_token(row)]
    # the credential ended meanwhile (deleted): the running turn gets nothing new
    assert browser.delete(f"/api/auth/api-credentials/{row.id}").status_code == 200
    from app.core.errors import AppError

    with pytest.raises(AppError) as refused:
        delegation.refreshed()
    assert refused.value.code == "auth.sign_in_again"


def test_an_outage_of_the_provider_is_not_a_refusal(browser, provider, admin, program, data,
                                                    carrier_on, bootstrapped):
    ada = signed_in(browser, provider, admin)
    token = console_credential(browser, provider)["token"]
    provider.down = True
    answer = invoke(program, token, make_agent())
    provider.down = False
    assert answer.status_code == 200
    assert data.coa() is None and why_of(data) == "token_unavailable"
    assert len(credentials(ada.id)) == 1


def test_the_same_person_is_the_same_principal_on_either_entrance(browser, provider, admin,
                                                                  program):
    from app.services import api_access, principal_mint

    ada = signed_in(browser, provider, admin)
    token = console_credential(browser, provider)["token"]
    db = SessionLocal()
    try:
        access = api_access.resolve(db, token)
    finally:
        db.close()
    via_api = Principal.from_api_access(access)
    identity = type("I", (), {"username": ada.username, "role": ada.role, "user_id": ada.id})()
    via_console = Principal.from_identity(identity)
    assert via_api.kind == "user" and via_api.entities() == via_console.entities()
    assert principal_mint._principal_key(via_api) == principal_mint._principal_key(via_console)  # noqa: SLF001
    assert via_api.credential == access.credential_id and via_console.credential is None
    assert "credential" not in str(via_api.entities())      # not an entity attribute
    assert coa_delegation.entry_of(via_api) == "api"
    assert coa_delegation.entry_of(via_console) == "console"
    assert coa_delegation.entry_of(Principal.system()) is None


# ─── what the person sees ──────────────────────────────────────────────────────


def test_agents_follow_the_persons_own_visibility(app, provider, admin, program):
    with console(app) as hers, console(app) as his:
        ada = signed_in(hers, provider, admin)
        bob = signed_in(his, provider, admin, BOB)
        hers_token = console_credential(hers, provider)["token"]
        his_token = console_credential(his, provider, BOB)["token"]
        mine = make_agent(name="adas")
        db = SessionLocal()
        try:
            db.merge(mine).created_by = ada.id
            db.get(Workspace, DEFAULT_WORKSPACE_ID).settings = {
                "resource_visibility": "isolated"}
            db.commit()
        finally:
            db.close()
        assert [a["id"] for a in program.get("/v1/agents", headers=bearer(hers_token))
                .json()["agents"]] == [mine.id]
        assert program.get("/v1/agents", headers=bearer(his_token)).json()["agents"] == []
        hidden = program.post(f"/v1/agents/{mine.id}/invoke", headers=bearer(his_token),
                              json={"prompt": "hi"})
        assert hidden.status_code == 404 and hidden.json()["code"] == "agent.not_found"
        assert bob.id


def test_an_agent_of_another_environment_reads_as_missing(browser, provider, admin, program):
    signed_in(browser, provider, admin)
    token = console_credential(browser, provider)["token"]
    agent = make_agent()
    db = SessionLocal()
    try:
        db.merge(agent).workspace_id = "elsewhere"
        db.commit()
    finally:
        db.close()
    assert program.get("/v1/agents", headers=bearer(token)).json()["agents"] == []
    gone = program.post(f"/v1/agents/{agent.id}/invoke", headers=bearer(token),
                        json={"prompt": "hi"})
    assert gone.status_code == 404


# ─── limits ────────────────────────────────────────────────────────────────────


def test_valid_calls_are_limited_per_person_not_per_credential_or_source(
        app, provider, admin, program, monkeypatch):
    monkeypatch.setattr(get_settings(), "api_access_user_rate_per_minute", 5)
    with console(app) as hers, console(app) as his:
        signed_in(hers, provider, admin)
        signed_in(his, provider, admin, BOB)
        one = console_credential(hers, provider, name="one")["token"]
        two = console_credential(hers, provider, name="two")["token"]
        bobs = console_credential(his, provider, BOB)["token"]
        codes = [me(program, one).status_code for _ in range(3)]
        codes += [me(program, two).status_code for _ in range(2)]
        assert codes == [200] * 5
        limited = me(program, two)                    # her sixth call, whichever credential
        assert limited.status_code == 429 and limited.json()["code"] == "api.rate_limited"
        assert int(limited.headers["retry-after"]) >= 1
        assert limited.json()["detail"]["limit_per_minute"] == 5
        assert me(program, bobs).status_code == 200   # from the same address: not his problem
        # a refused call is not counted, and the window slides
        later = login_guard.time.time() + 61
        monkeypatch.setattr(login_guard.time, "time", lambda: later)
        assert me(program, one).status_code == 200
    assert type(get_settings()).model_fields["api_access_user_rate_per_minute"].default == 60


def test_the_per_person_limit_can_be_switched_off(browser, provider, admin, program, monkeypatch):
    monkeypatch.setattr(get_settings(), "api_access_user_rate_per_minute", 0)
    signed_in(browser, provider, admin)
    token = console_credential(browser, provider)["token"]
    assert {me(program, token).status_code for _ in range(70)} == {200}


def test_an_invalid_credential_is_a_401_however_many_the_source_has_sent(
        browser, provider, admin, program, monkeypatch, caplog):
    """Invalid credentials from one source are never answered 429, however many: behind
    the load balancer anybody could otherwise hide "your credential ended, pair again"
    from everybody. The window only writes the journal."""
    monkeypatch.setattr(get_settings(), "auth_api_credential_ip_limit", 4)
    caplog.set_level(logging.WARNING, logger="launchpad.auth")
    signed_in(browser, provider, admin)
    token = console_credential(browser, provider)["token"]
    answers = [me(program, f"lpat_bogus{i}") for i in range(9)]
    assert [answer.status_code for answer in answers] == [401] * 9
    assert {answer.json()["code"] for answer in answers} == {"auth.invalid_token"}
    assert caplog.text.count("/v1 credential rate limit") == 1  # noted once, as it fills
    assert me(program, token).status_code == 200  # the valid credential, same address
    # … and one that ended is told so: 401, the answer the helper pairs again on
    assert browser.delete("/api/auth/api-credentials").status_code == 200
    ended = me(program, token)
    assert (ended.status_code, ended.json()["code"]) == (401, "auth.invalid_token")
    assert program.get("/v1/me").json()["code"] == "auth.missing_token"


def test_a_dead_credential_and_a_made_up_one_answer_alike(browser, provider, admin, program):
    signed_in(browser, provider, admin)
    token = console_credential(browser, provider)["token"]
    assert browser.delete("/api/auth/api-credentials").status_code == 200
    dead, bogus = me(program, token), me(program, "lpat_" + "x" * 43)
    assert dead.status_code == bogus.status_code == 401
    assert dead.json() == bogus.json()                   # /v1 never says why
    assert dead.json()["code"] == "auth.invalid_token"


def test_last_use_is_stamped_at_most_once_a_minute(browser, provider, admin, program, clock):
    ada = signed_in(browser, provider, admin)
    token = console_credential(browser, provider)["token"]
    assert me(program, token).status_code == 200
    (first,) = credentials(ada.id)
    clock.forward(seconds=30)
    assert me(program, token).status_code == 200
    assert credentials(ada.id)[0].last_used_at == first.last_used_at
    clock.forward(seconds=31)
    assert me(program, token).status_code == 200
    assert credentials(ada.id)[0].last_used_at > first.last_used_at


def test_a_credential_in_constant_use_is_never_idle_however_short_the_limit(
        browser, provider, admin, program, clock, monkeypatch):
    """With an idle limit as short as the stamp's resolution, a credential called every
    20 seconds does not look idle after a minute."""
    monkeypatch.setattr(get_settings(), "api_access_idle_seconds", 60)
    signed_in(browser, provider, admin)
    token = console_credential(browser, provider)["token"]
    for _ in range(12):                      # four minutes of a call every 20 seconds
        clock.forward(seconds=20)
        assert me(program, token).status_code == 200
    clock.forward(seconds=61)                # and then it rests for the limit
    assert me(program, token).status_code == 401


def test_a_demoted_or_promoted_account_is_read_per_call(browser, provider, admin, program):
    ada = signed_in(browser, provider, admin)
    token = console_credential(browser, provider)["token"]
    assert me(program, token).json()["role"] == "member"
    db = SessionLocal()
    try:
        db.get(User, ada.id).role = "admin"
        db.commit()
    finally:
        db.close()
    assert me(program, token).json()["role"] == "admin"
