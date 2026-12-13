"""What agents remember about a person goes when the person's account goes.

Memory is filed under `<agent id>__<user name>`, and a user name can be applied for again
after its account is deleted. Until this rule a delete removed the account and left the
memory: the next person approved under the name was recalled the last one's preferences in
their first conversation, and the memory page showed them those records as their own.

The delete is by exact actor (the way a replay partition is deleted), in S3 and in the
index; a disabled account keeps its memory; what could not be removed is said in the
answer and the account is deleted all the same. `unowned` lists what earlier deletes left
and deletes nothing.
"""

from __future__ import annotations

import importlib.util
import io
from pathlib import Path

import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient

from app.core import naming
from app.core.config import get_settings
from app.core.db import SessionLocal
from app.main import create_app
from app.models.ledger import Agent, User
from app.services import memory_access, person_memory
from app.services import opensearch_http as core
from app.services.strands_eval.replay_partition import replay_actor
from tests import accounts
from tests.conftest import set_default_resources, ws_ctx
from tests.model_fixtures import GW_GLM

BUCKET = "bkt"
STORE = "launchpad_memory-default"
RESOURCES = {
    "artifacts_bucket": BUCKET, "memory_id": STORE, "memory_bucket": BUCKET,
    "memory_prefix": "memory", "memory_os_endpoint": "search-lp.example",
}
A = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
B = "0c1d2e3f4a5b46c7d8e9f0a1b2c3d4e5"
GONE = "9f8e7d6c5b4a43210fedcba987654321"      # an agent that was deleted
ADMIN = {"username": "operator", "password": "s3cret-pass"}
REPLAY = replay_actor(A, "job-1", "s" * 40)    # a replay's partition, by the one rule

# every actor of the bucket and the index, and whose it is
CAROLS = [f"{A}__carol", f"{B}__carol"]
OTHERS = [
    f"{A}__carol2",                 # a name that begins alike
    f"{A}__x__carol",               # a name that ends alike (the human part is `x__carol`)
    f"{A}__Carol",                  # another spelling is another name
    f"{A}__dave",
    REPLAY,                         # a replay's partition: nobody's
    f"{A}__a2a__ctx-1",             # an A2A context's
    "carol",                        # an actor of no agent (written outside the platform)
]


def _fill(world, actors=None, *, snapshots=True, records=True) -> None:
    index = naming.memory_index()
    world.opensearch.ensure_index(index, core.memory_index_body())
    for actor in actors if actors is not None else CAROLS + OTHERS:
        if snapshots:
            for name in ("session_s1/session.json",
                         "session_s1/events/20261213T000000000000Z_ab12cd34.json"):
                world.s3.put_object(Bucket=BUCKET, Key=f"memory/{STORE}/{actor}/{name}",
                                    Body=b"{}")
        if records:
            for i, (namespace, strategy) in enumerate((
                    (f"/facts/{actor}", "semantic"), (f"/preferences/{actor}", "user_preference"),
                    (f"/summaries/{actor}/s1", "summarization"))):
                world.opensearch.put_doc(index, f"{actor}-{i}", {
                    "store_id": STORE, "actor_id": actor, "namespace": namespace,
                    "strategy": strategy, "text": "t"})


def _actors_left(world) -> tuple[set[str], set[str]]:
    in_s3 = {key.split("/")[2] for (_b, key) in world.s3.objects if key.startswith("memory/")}
    in_index = {doc["actor_id"] for doc in
                world.opensearch.indices.get(naming.memory_index(), {}).values()}
    return in_s3, in_index


@pytest.fixture
def workspaces():
    return [ws_ctx(RESOURCES, id="default"), ws_ctx(RESOURCES, id="second")]


def test_the_persons_memory_goes_with_every_agent_and_nobody_elses_does(
        memory_access_world, workspaces):
    world = memory_access_world
    _fill(world)
    done = person_memory.purge(workspaces, "carol")
    # two workspaces share the one bucket and index: counted once
    assert done.as_dict() == {"actors": 2, "objects": 4, "records": 6, "failed": []}
    in_s3, in_index = _actors_left(world)
    assert in_s3 == set(OTHERS) and in_index == set(OTHERS)
    assert person_memory.purge(workspaces, "carol").as_dict() == {
        "actors": 0, "objects": 0, "records": 0, "failed": []}


def test_records_whose_events_have_expired_go_too(memory_access_world, workspaces):
    """The bucket expires events after ninety days; the records stay until deleted."""
    world = memory_access_world
    _fill(world, CAROLS, snapshots=False)
    _fill(world, [f"{A}__dave"])
    done = person_memory.purge(workspaces, "carol")
    assert (done.actors, done.objects, done.records) == (2, 0, 6)
    assert _actors_left(world) == ({f"{A}__dave"}, {f"{A}__dave"})


def test_what_cannot_be_removed_is_said_and_the_rest_is_removed(
        memory_access_world, workspaces, monkeypatch):
    world = memory_access_world
    _fill(world)

    def refused(*, Bucket, Delete, **kw):
        return {"Errors": [{"Key": o["Key"], "Code": "AccessDenied"} for o in Delete["Objects"]]}

    monkeypatch.setattr(world.s3, "delete_objects", refused)
    done = person_memory.purge(workspaces, "carol")
    assert done.records == 6 and done.objects == 0
    assert done.failed == ["snapshots: 2 of 2 objects refused (AccessDenied ×2)"] * 2
    assert not any("carol" in line or "memory/" in line for line in done.failed)

    def down(*_a, **_k):
        raise core.OpenSearchError(503, "busy")

    _fill(world, CAROLS, snapshots=False)
    monkeypatch.setattr(world.opensearch, "search", down)
    done = person_memory.purge(workspaces, "carol")
    assert "records not deleted (HTTP 503)" in done.failed
    assert f"{A}__carol" in _actors_left(world)[1]


def test_a_listing_that_fails_never_raises(memory_access_world, workspaces, monkeypatch):
    def denied(**_kw):
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "ListObjectsV2")

    monkeypatch.setattr(memory_access_world.s3, "list_objects_v2", denied)
    memory_access_world.opensearch.ensure_index(naming.memory_index(), core.memory_index_body())
    done = person_memory.purge(workspaces, "carol")
    assert done.failed == ["snapshots not listed (AccessDenied)"]


def test_an_index_with_more_actors_than_one_read_returns_is_an_error_not_a_part(
        memory_access_world, workspaces, monkeypatch):
    world = memory_access_world
    _fill(world)
    monkeypatch.setattr(person_memory, "_ACTOR_LIMIT", 3)
    done = person_memory.purge(workspaces, "carol")
    assert done.records == 0
    assert done.failed == ["records not deleted (more than 3 actors in the memory index)"]


# ── through the Users route ─────────────────────────────────────────────────────────


@pytest.fixture
def admin(monkeypatch, memory_access_world):
    monkeypatch.setenv("LAUNCHPAD_AUTH_USERNAME", ADMIN["username"])
    monkeypatch.setenv("LAUNCHPAD_AUTH_PASSWORD", ADMIN["password"])
    get_settings.cache_clear()
    with TestClient(create_app()) as client:
        set_default_resources(RESOURCES)
        assert client.post("/api/auth/login", json=ADMIN).status_code == 200
        yield client
    get_settings.cache_clear()


def _user_id(username: str) -> str:
    db = SessionLocal()
    try:
        return db.query(User).filter(User.username == username).one().id
    finally:
        db.close()


def test_deleting_an_account_removes_what_agents_remember_about_the_person(
        admin, memory_access_world):
    world = memory_access_world
    accounts.first_sign_in("carol", "carol@acme.example")
    accounts.first_sign_in("dave", "dave@acme.example")
    _fill(world)
    answer = admin.delete(f"/api/users/{_user_id('carol')}")
    assert answer.status_code == 200
    assert answer.json() == {"ok": True, "identity": "unmanaged", "memory": {
        "actors": 2, "objects": 4, "records": 6, "failed": []}}
    in_s3, in_index = _actors_left(world)
    assert in_s3 == set(OTHERS) and in_index == set(OTHERS)
    # the name is free again, and whoever is approved under it starts with nothing
    accounts.first_sign_in("carol", "carol-the-second@acme.example")
    assert not {a for a in _actors_left(world)[1] if person_memory.is_persons(a, "carol")}


def test_disabling_an_account_keeps_its_memory(admin, memory_access_world):
    world = memory_access_world
    accounts.first_sign_in("carol", "carol@acme.example")
    _fill(world, CAROLS)
    user_id = _user_id("carol")
    assert admin.patch(f"/api/users/{user_id}", json={"status": "active"}).status_code == 200
    assert admin.patch(f"/api/users/{user_id}", json={"status": "disabled"}).status_code == 200
    assert _actors_left(world) == (set(CAROLS), set(CAROLS))


def test_a_delete_that_is_refused_removes_nothing(admin, memory_access_world, monkeypatch):
    from app.core.errors import AppError
    from app.services import idp_applications

    def kept(*_a, **_k):
        raise AppError("users.identity_kept", "kept", status_code=409)

    monkeypatch.setattr(idp_applications, "delete_identity", kept)
    accounts.first_sign_in("carol", "carol@acme.example")
    _fill(memory_access_world, CAROLS)
    assert admin.delete(f"/api/users/{_user_id('carol')}").status_code == 409
    assert _actors_left(memory_access_world) == (set(CAROLS), set(CAROLS))


def test_memory_that_cannot_be_removed_does_not_keep_the_account(
        admin, memory_access_world, monkeypatch):
    def down(*_a, **_k):
        raise core.OpenSearchError(503, "busy")

    accounts.first_sign_in("carol", "carol@acme.example")
    _fill(memory_access_world, CAROLS, snapshots=False)
    monkeypatch.setattr(memory_access_world.opensearch, "search", down)
    user_id = _user_id("carol")
    answer = admin.delete(f"/api/users/{user_id}")
    assert answer.status_code == 200
    assert answer.json()["memory"]["failed"] == ["records not deleted (HTTP 503)"]
    assert admin.get("/api/users").json()["total"] == 0


# ── what earlier deletes left: listed, never deleted ───────────────────────────────


def _script():
    path = Path(__file__).resolve().parents[1] / "scripts" / "agent_memory.py"
    spec = importlib.util.spec_from_file_location("agent_memory_script_unowned", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_memory_under_a_name_no_account_has_is_listed_and_nothing_is_deleted(
        admin, memory_access_world):
    world = memory_access_world
    accounts.first_sign_in("dave", "dave@acme.example")
    db = SessionLocal()
    db.add(Agent(id=A, name="alpha", method="zip_runtime", status="active",
                 workspace_id="default", spec={"name": "alpha", "model_id": GW_GLM}))
    db.commit()
    db.close()
    from app.services import users

    # `river` is whoever uses a console that has sign-in turned off: not an unowned name
    _fill(world, [f"{A}__carol", f"{A}__dave", REPLAY, f"{A}__a2a__ctx-1",
                  f"{A}__{ADMIN['username']}", f"{A}__{users.OPEN_CONSOLE_ACTOR}", "carol"])
    _fill(world, [f"{GONE}__erin"], snapshots=False)
    before = (dict(world.s3.objects), {k: dict(v) for k, v in world.opensearch.indices.items()})
    rows = person_memory.unowned(
        memory_access.contexts(SessionLocal()).values(),
        {"dave", ADMIN["username"], users.OPEN_CONSOLE_ACTOR}, {A})
    assert [(r.human, r.agent_id, r.agent_known, r.in_snapshots, r.in_records) for r in rows] == [
        ("carol", A, True, True, True), ("erin", GONE, False, False, True)]

    out = io.StringIO()
    assert _script().unowned(out=out) == 0
    text = out.getvalue()
    assert f"user name carol · agent alpha ({A}) · events and snapshots + long-term records" in text
    assert f"user name erin · agent (agent deleted) ({GONE}) · long-term records" in text
    assert "2 memory partition(s) are filed under a user name no account has; nothing was deleted" \
        in text
    assert "dave" not in text and "replay" not in text and ADMIN["username"] not in text
    assert users.OPEN_CONSOLE_ACTOR not in text
    assert (dict(world.s3.objects),
            {k: dict(v) for k, v in world.opensearch.indices.items()}) == before
    assert world.opensearch.writes == []


def test_one_unowned_name_is_counted_first_and_deleted_only_when_told(
        admin, memory_access_world):
    world = memory_access_world
    accounts.first_sign_in("dave", "dave@acme.example")
    _fill(world, CAROLS + OTHERS + [f"{A}__dave"])
    script = _script()

    out = io.StringIO()
    assert script.forget("carol", apply=False, out=out) == 1
    assert out.getvalue().splitlines() == [
        "user name carol: 2 memory partition(s) · 4 object(s) · 6 long-term record(s)",
        "nothing was deleted (give --apply)"]
    assert set(CAROLS) <= _actors_left(world)[0]

    out = io.StringIO()
    assert script.forget("carol", apply=True, out=out) == 0
    assert "deleted: 2 memory partition(s) · 4 object(s) · 6 long-term record(s)" in out.getvalue()
    in_s3, in_index = _actors_left(world)
    assert in_s3 == set(OTHERS) | {f"{A}__dave"} and in_index == in_s3
    out = io.StringIO()
    assert script.forget("carol", apply=False, out=out) == 0


@pytest.mark.parametrize("name", ["dave", ADMIN["username"]])
def test_the_memory_of_a_name_that_has_an_account_is_never_deleted_by_hand(
        admin, memory_access_world, name):
    world = memory_access_world
    accounts.first_sign_in("dave", "dave@acme.example")
    _fill(world, [f"{A}__{name}"])
    out = io.StringIO()
    assert _script().forget(name, apply=True, out=out) == 2
    assert out.getvalue().startswith(f"refused: an account named {name} exists")
    assert _actors_left(world) == ({f"{A}__{name}"}, {f"{A}__{name}"})
    assert world.opensearch.requests == []
