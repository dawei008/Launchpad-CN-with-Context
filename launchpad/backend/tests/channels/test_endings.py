"""What ends a binding (`docs/cn/interfaces/channels.md` §5): everything that ends an access
credential, each tried on a channel credential; taking the channel off; and the record
that stays."""

from __future__ import annotations

import pytest
import sqlalchemy as sa

from app.core.db import SessionLocal, engine, init_db
from app.models.ledger import (
    ApiCredential,
    ApiPairing,
    Channel,
    ChannelBinding,
    ChannelBindingEvent,
    ChannelPairing,
    User,
)
from app.services import api_access, channels
from app.services import users as users_service
from tests.api_access.conftest import kept_token
from tests.channels.conftest import (
    ADA,
    BOB,
    S1,
    S2,
    bound,
    channel,
    confirm,
    console,
    credentials,
    events,
    hand_in,
    number,
    open_binding,
    opened,
    revoked,
    rows,
    signed_in,
    via,
)
from tests.coa_delegation.conftest import make_agent

# every way an access credential ends: (what happens, the reason the record keeps)


def _sign_out(hers, admin, ada, provider, bot, ch, got, clock):
    assert hers.post("/api/auth/logout").status_code == 200


def _logout_notification(hers, admin, ada, provider, bot, ch, got, clock):
    answer = hers.post("/api/auth/oidc/backchannel-logout", data={
        "logout_token": provider.logout_token(sub=ADA["sub"], sid=ADA["sid"])})
    assert answer.status_code == 200, answer.text


def _disabled(hers, admin, ada, provider, bot, ch, got, clock):
    assert admin.patch(f"/api/users/{ada.id}", json={"status": "disabled"}).status_code == 200


def _deleted(hers, admin, ada, provider, bot, ch, got, clock):
    assert admin.delete(f"/api/users/{ada.id}").status_code in (200, 204)


def _disabled_at_the_provider(hers, admin, ada, provider, bot, ch, got, clock):
    db = SessionLocal()
    try:
        assert users_service.disable_for_provider(db, db.get(User, ada.id), "disabled")
    finally:
        db.close()


def _account_expired(hers, admin, ada, provider, bot, ch, got, clock):
    assert admin.patch(f"/api/users/{ada.id}",
                       json={"expires_at": "2020-01-01T00:00:00Z"}).status_code == 200


def _grant_withdrawn(hers, admin, ada, provider, bot, ch, got, clock):
    assert admin.patch(f"/api/users/{ada.id}", json={"workspace_ids": []}).status_code == 200


def _seven_days(hers, admin, ada, provider, bot, ch, got, clock):
    for _ in range(4):      # in use every other day: never idle, and still over on day 8
        clock.forward(days=2)
        bot.get("/v1/me", headers=via(ch, got["access_token"]))


def _three_idle_days(hers, admin, ada, provider, bot, ch, got, clock):
    clock.forward(days=3, minutes=1)


def _revoked_by_its_owner(hers, admin, ada, provider, bot, ch, got, clock):
    assert hers.delete(f"/api/auth/api-credentials/{got['credential_id']}").status_code in (
        200, 204)


def _all_revoked_by_their_owner(hers, admin, ada, provider, bot, ch, got, clock):
    assert hers.delete("/api/auth/api-credentials").status_code == 200


def _revoked_by_an_administrator(hers, admin, ada, provider, bot, ch, got, clock):
    assert admin.delete(f"/api/auth/api-credentials/{got['credential_id']}").status_code in (
        200, 204)


def _unbound_in_the_chat(hers, admin, ada, provider, bot, ch, got, clock):
    # what the channel's process does for "unbind": gives the credential back
    assert bot.post("/v1/auth/logout", headers=via(ch, got["access_token"])).json() == {
        "ended": True}


def _refused_by_the_provider(hers, admin, ada, provider, bot, ch, got, clock):
    api_access.provider_refused(got["credential_id"])


ENDINGS = [
    (_sign_out, "signed_out"), (_logout_notification, "provider_logout"),
    (_disabled, "account_disabled"), (_deleted, "account_deleted"),
    (_disabled_at_the_provider, "disabled_at_provider"),
    (_account_expired, "account_expired"), (_grant_withdrawn, "no_workspace_grant"),
    (_seven_days, "expired"), (_three_idle_days, "idle"),
    (_revoked_by_its_owner, "revoked_by_owner"),
    (_all_revoked_by_their_owner, "revoked_by_owner"),
    (_revoked_by_an_administrator, "revoked_by_administrator"),
    (_unbound_in_the_chat, "unbound_in_chat"),
    (_refused_by_the_provider, "provider_refused"),
]


@pytest.mark.parametrize(("ended", "reason"), ENDINGS, ids=[e[0].__name__ for e in ENDINGS])
def test_whatever_ends_an_access_credential_ends_the_binding(app, provider, admin, bot, clock,
                                                             ended, reason):
    with console(app) as hers, console(app) as his:
        ada = signed_in(hers, provider, admin)
        signed_in(his, provider, admin, BOB)
        ch = channel()
        got = bound(bot, hers, provider, ch, S1)
        bobs = bound(bot, his, provider, ch, S2, BOB)
        assert bot.get("/v1/me", headers=via(ch, got["access_token"])).status_code == 200
        ended(hers, admin, ada, provider, bot, ch, got, clock)
        refused = bot.get("/v1/me", headers=via(ch, got["access_token"]))
        assert refused.status_code == 401 and refused.json()["code"] == "auth.invalid_token"
        assert credentials(ada.id) == []
        # the binding went with its credential, and the record says when and why
        assert [b.subject for b in rows(ChannelBinding)] == [S2]
        assert ("ended", reason, S1, "ada") in events(), events()
        if ended not in (_seven_days, _three_idle_days):
            # nobody else's (a clock that moved a week ended Bob's as well)
            assert bot.get("/v1/me", headers=via(ch, bobs["access_token"], S2)).json()[
                "username"] == "bob"


def test_the_sweep_ends_a_binding_nobody_uses_and_records_why(browser, provider, admin, bot,
                                                              clock):
    ada = signed_in(browser, provider, admin)
    ch = channel()
    bound(bot, browser, provider, ch)
    clock.forward(days=8)
    db = SessionLocal()
    try:
        assert api_access.purge(db) == 1
        db.commit()
    finally:
        db.close()
    assert credentials(ada.id) == [] and rows(ChannelBinding) == []
    assert events()[-1] == ("ended", "expired", S1, "ada")


# ─── taking the channel off ──────────────────────────────────────────────────────────


def test_ending_a_channel_ends_its_credentials_in_the_ledger(app, provider, admin, bot):
    with console(app) as hers, console(app) as his:
        signed_in(hers, provider, admin)
        signed_in(his, provider, admin, BOB)
        first = channel(make_agent(name="analyst"))
        second = channel(make_agent(name="planner"), name="排班助手", app_id="cli_ffffffffffff")
        s_other = S2.replace("cli_a1b2c3d4e5f6", "cli_ffffffffffff")
        got = bound(bot, hers, provider, first, S1)
        kept = bound(bot, his, provider, second, s_other, BOB)
        waiting = opened(bot, first, S2)
        db = SessionLocal()
        try:
            assert channels.end(db, first["id"]) == 1
        finally:
            db.close()
        # the ledger: the credential and its binding are GONE, not merely refused — a row
        # left behind would be kept alive at the provider every two hours for a week
        assert [c.id for c in credentials()] == [kept["credential_id"]]
        assert [b.channel_id for b in rows(ChannelBinding)] == [second["id"]]
        assert events()[-1] == ("ended", "channel_ended", S1, "ada")
        assert {c.id: c.status for c in rows(Channel)} == {first["id"]: "ended",
                                                           second["id"]: "active"}
        # what was waiting to be confirmed is gone with it
        assert rows(ChannelPairing) == [] and rows(ApiPairing) == []
        # the key: opens nothing, collects nothing, goes with no credential
        assert open_binding(bot, first, S2).status_code == 401
        assert hand_in(bot, first, waiting["device_code"], "000000", S2).status_code == 401
        assert bot.get("/v1/me", headers=via(first, got["access_token"], S1)).status_code == 401
        # the other channel is untouched
        assert bot.get("/v1/me", headers=via(second, kept["access_token"], s_other)
                       ).status_code == 200


def test_ending_a_channel_revokes_the_kept_sign_in_at_the_provider(app, provider, admin, bot):
    """A binding confirmed from a browser whose console session is gone: the provider
    session's last record is the binding, so ending the channel revokes its token there."""
    with console(app) as hers:
        signed_in(hers, provider, admin)
        ch = channel()
        got = bound(bot, hers, provider, ch)
        (row,) = credentials()
        token = kept_token(row)
        db = SessionLocal()
        try:   # the console sign-in lapses; the binding lives on (its token is held)
            users_service.forget_kept(db, sign_ins=db.query(users_service.OidcSession).all())
            db.commit()
            assert channels.end(db, ch["id"]) == 1
        finally:
            db.close()
        assert credentials() == []
        assert token in revoked(provider)
        assert bot.get("/v1/me", headers=via(ch, got["access_token"])).status_code == 401


def test_an_ended_channels_confirmation_under_way_binds_nobody(browser, provider, admin, bot):
    signed_in(browser, provider, admin)
    ch = channel()
    request = opened(bot, ch)
    confirm(browser, provider, request["code"])
    digits = number(browser, request["code"])
    db = SessionLocal()
    try:
        assert channels.end(db, ch["id"]) == 0
    finally:
        db.close()
    assert hand_in(bot, ch, request["device_code"], digits).status_code == 401
    assert credentials() == [] and rows(ChannelPairing) == [] and rows(ApiPairing) == []


# ─── the record that stays ───────────────────────────────────────────────────────────


def test_the_record_outlives_the_credential_the_account_and_the_channel(browser, provider,
                                                                        admin, bot):
    ada = signed_in(browser, provider, admin)
    ch = channel()
    got = bound(bot, browser, provider, ch)
    assert admin.delete(f"/api/users/{ada.id}").status_code in (200, 204)
    db = SessionLocal()
    try:
        channels.end(db, ch["id"])
        db.query(Channel).delete()             # even the channel's row
        db.commit()
        found = channels.history(db, account="ada")
        by_tail = channels.history(db, sender="st0001")
        by_id = channels.history(db, account=ada.id, channel_id=ch["id"])
        nobody = channels.history(db, account="bob")
    finally:
        db.close()
    assert rows(ApiCredential) == [] and rows(ChannelBinding) == []
    assert [e["event"] for e in found] == ["ended", "bound"]          # newest first
    assert found == by_tail == by_id and nobody == []
    first = found[-1]
    # the WHOLE sender id, the account, the credential, the channel, its Agent
    assert first["sender"] == S1 and first["username"] == "ada" and first["user_id"] == ada.id
    assert first["credential_id"] == got["credential_id"] and first["channel"] == "数据助手"
    assert first["agent_id"] == ch["agent"].id and first["at"]
    assert found[0]["reason"] == "account_deleted"


def test_the_ledger_itself_refuses_to_change_or_delete_a_row_of_the_record(
        browser, provider, admin, bot):
    """Append-only is the ledger's own rule (two triggers, `core/db.py`), not a habit of
    the code: an ORM delete, an assignment to a row that was read, a statement of any
    kind, an insert that replaces — each is refused and the row is as it was. Adding rows
    goes on."""
    signed_in(browser, provider, admin)
    ch = channel()
    bound(bot, browser, provider, ch, S1)
    before = events()
    assert before == [("bound", None, S1, "ada")]

    def orm_delete(db):
        db.delete(db.query(ChannelBindingEvent).first())

    def orm_assign(db):
        db.query(ChannelBindingEvent).first().username = "somebody-else"

    def core_delete(db):
        db.execute(sa.delete(ChannelBindingEvent))

    def core_update(db):
        db.execute(sa.update(ChannelBindingEvent).values(why="rewritten"))

    def raw_delete(db):
        db.execute(sa.text("DELETE FROM channel_binding_events"))

    def raw_update(db):
        db.execute(sa.text("UPDATE channel_binding_events SET subject = 'x'"))

    # REPLACE deletes the row in its way and inserts another: SQLite fires no delete
    # trigger for that (unless recursive triggers are on), so an insert over a row that
    # exists is refused by a trigger of its own
    columns = ("id, at, event, why, channel_id, channel_kind, channel_name, environment, "
               "agent_id, subject, user_id, username, credential_id")
    rewritten = (f"INTO channel_binding_events ({columns}) SELECT id, at, event, why, "
                 "channel_id, channel_kind, channel_name, environment, agent_id, "
                 "'somebody:else:ou_x', user_id, 'mallory', credential_id "
                 "FROM channel_binding_events")

    def replace_into(db):
        db.execute(sa.text(f"REPLACE {rewritten}"))

    def insert_or_replace(db):
        db.execute(sa.text(f"INSERT OR REPLACE {rewritten}"))

    def upsert(db):
        db.execute(sa.text(f"INSERT {rewritten} WHERE true "
                           "ON CONFLICT (id) DO UPDATE SET username = 'mallory'"))

    for attempt in (orm_delete, orm_assign, core_delete, core_update, raw_delete, raw_update,
                    replace_into, insert_or_replace, upsert):
        db = SessionLocal()
        try:
            with pytest.raises(sa.exc.DBAPIError, match="append-only"):
                attempt(db)
                db.commit()
        finally:
            db.rollback()
            db.close()
        assert events() == before, attempt.__name__
    # the record still grows
    bound(bot, browser, provider, ch, S2)
    assert [event[0] for event in events()] == ["bound", "ended", "bound"]


def test_a_ledger_from_before_the_triggers_gets_them_at_the_next_start(app):
    """`init_db` makes the two triggers with every start: a ledger whose table a release
    without them created is append-only from the first start of this one."""
    def names() -> list[str]:
        with engine.connect() as conn:
            return sorted(row[0] for row in conn.execute(sa.text(
                "SELECT name FROM sqlite_master WHERE type = 'trigger' "
                "AND tbl_name = 'channel_binding_events'")))

    every = ["channel_binding_events_no_delete", "channel_binding_events_no_replace",
             "channel_binding_events_no_update"]
    assert names() == every
    with engine.begin() as conn:
        for name in every:
            conn.execute(sa.text(f"DROP TRIGGER {name}"))
    assert names() == []
    init_db(engine)
    assert names() == every


def test_nothing_updates_or_deletes_the_record(app):
    """Append-only by construction: no statement in the product updates or deletes a row
    of the binding record (`channels._record` adds them)."""
    import pathlib
    import re

    root = pathlib.Path(__file__).resolve().parents[2] / "app"
    pattern = re.compile(
        r"(delete|update)\(\s*ChannelBindingEvent"
        r"|query\(ChannelBindingEvent\)[^\n]*\.(delete|update)\("
        r"|(DELETE\s+FROM|UPDATE)\s+channel_binding_events", re.IGNORECASE)
    touching = [(path.name, match.group(0)) for path in root.rglob("*.py")
                for match in pattern.finditer(path.read_text(encoding="utf-8"))]
    assert touching == [], touching
    assert ChannelBindingEvent.__tablename__ == "channel_binding_events"
