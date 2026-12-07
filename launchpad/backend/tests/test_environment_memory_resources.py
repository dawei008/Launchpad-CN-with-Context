"""The memory page shows this environment's memory resources, not the account's.

`services/memory_ownership.py` says whose a memory is — the bootstrap memory and the
ones a `ManagedMemory` row names — and every per-id route asks it. So do:

* the list: an unmanaged memory is sent to an administrator only (to adopt from); a
  member is shown nothing of it;
* the overview's table of the workspace's memories (记忆 → 资源概览): it names no memory
  the workspace does not manage and, under workspace isolation, none of another member's.
"""

from types import SimpleNamespace

import pytest

import app.services.memory_backend as memory_backend
from app.core.db import DEFAULT_WORKSPACE_ID
from app.models.ledger import ManagedMemory
from tests import accounts
from tests import test_visibility as tv
from tests.conftest import set_default_resources
from tests.test_conversation_privacy import _person
from tests.test_visibility import _add, _isolate

app, admin = tv.app, tv.admin

DEFAULT, MINE, THEIRS, FOREIGN = ("launchpad_memory-DEFAULT1", "ida_notes-AAAA1111",
                                  "ned_notes-BBBB2222", "another_environment-CCCC3333")


def _item(memory_id: str) -> dict:
    return {"id": memory_id, "arn": None, "name": memory_id.split("-")[0], "status": "ACTIVE",
            "is_default": memory_id == DEFAULT, "created_at": None, "updated_at": None}


@pytest.fixture
def world(monkeypatch, app, admin):
    """ida and ned each made a memory; the backend also lists one this workspace does not
    manage. ida holds every member permission, `memory.manage` among them."""
    ida_id, ida = _person(app, "ida", permissions=accounts.BUILDER)
    ned_id, ned = _person(app, "ned", permissions=accounts.BUILDER)
    _carol_id, carol = _person(app, "carol", role="admin")
    set_default_resources({"memory_id": DEFAULT, "artifacts_bucket": "bucket"})
    for memory_id, user_id, name in ((MINE, ida_id, "ida"), (THEIRS, ned_id, "ned")):
        _add(ManagedMemory(workspace_id=DEFAULT_WORKSPACE_ID, memory_id=memory_id,
                           origin="created", created_by=user_id, created_by_name=name))
    everything = [DEFAULT, MINE, THEIRS, FOREIGN]
    calls: list[tuple[str, str]] = []

    def detail(_ws, memory_id, *_a, **_k):
        calls.append(("get", memory_id))
        return {**_item(memory_id), "strategies": []}

    def mutate(kind):
        def run(_ws, memory_id, *_a, **_k):
            calls.append((kind, memory_id))
            return {**_item(memory_id), "strategies": []}
        return run

    monkeypatch.setattr(memory_backend, "get_backend", lambda: SimpleNamespace(
        list_memory_resources=lambda _ws: {"items": [_item(m) for m in everything],
                                           "default_id": DEFAULT},
        memory_overview=lambda _ws: {
            "configured": True, "memory": _item(DEFAULT), "strategies": [], "actor_count": 0,
            "actor_count_truncated": False,
            "other_memories": [{**_item(m), "is_platform": m == DEFAULT} for m in everything]},
        get_memory_resource=detail, update_memory_resource=mutate("update"),
        delete_memory_resource=mutate("delete"),
    ))
    return SimpleNamespace(ida=ida, ned=ned, carol=carol, admin=admin, calls=calls)


def _listed(client) -> dict[str, bool]:
    response = client.get("/api/memory/resources")
    assert response.status_code == 200, response.text
    return {item["id"]: item["managed"] for item in response.json()["items"]}


def _overview(client) -> list[str]:
    response = client.get("/api/memory/overview")
    assert response.status_code == 200, response.text
    return [m["id"] for m in response.json()["other_memories"]]


def test_a_member_is_shown_the_environments_memories_only(world):
    for client in (world.ida, world.ned):
        assert _listed(client) == {DEFAULT: True, MINE: True, THEIRS: True}
        assert _overview(client) == [DEFAULT, MINE, THEIRS]
        for path in ("/api/memory/resources", "/api/memory/overview"):
            assert FOREIGN not in client.get(path).text


def test_a_memory_the_environment_does_not_manage_is_out_of_a_members_reach(world):
    base = f"/api/memory/resources/{FOREIGN}"
    for name, response in {
        "detail": world.ida.get(base),
        "edit": world.ida.put(base, json={"description": "mine now"}),
        "delete": world.ida.delete(base),
    }.items():
        assert response.status_code == 404, (name, response.text)
        assert response.json()["code"] == "memory.not_managed", (name, response.text)
    adopt = world.ida.post(f"{base}/adopt")
    assert adopt.status_code == 403 and adopt.json()["code"] == "auth.forbidden", adopt.text
    assert world.calls == [], "refused before the backend was asked"


@pytest.mark.parametrize("who", ["carol", "admin"])
def test_an_administrator_is_shown_the_unmanaged_ones_marked(world, who):
    client = getattr(world, who)
    assert _listed(client) == {DEFAULT: True, MINE: True, THEIRS: True, FOREIGN: False}
    # the overview's table is the environment's for everybody
    assert _overview(client) == [DEFAULT, MINE, THEIRS]


def test_an_administrator_adopts_one_and_members_then_see_it(world):
    adopted = world.carol.post(f"/api/memory/resources/{FOREIGN}/adopt")
    assert adopted.status_code == 200 and adopted.json()["managed"] is True, adopted.text
    assert _listed(world.ida)[FOREIGN] is True
    assert FOREIGN in _overview(world.ida)
    assert world.ida.get(f"/api/memory/resources/{FOREIGN}").status_code == 200


def test_under_isolation_the_overview_names_no_other_members_memory(world):
    _isolate()
    assert _listed(world.ida) == {DEFAULT: True, MINE: True}
    assert _overview(world.ida) == [DEFAULT, MINE]
    assert _overview(world.ned) == [DEFAULT, THEIRS]
    assert _overview(world.carol) == [DEFAULT, MINE, THEIRS]
