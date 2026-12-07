# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""More tests of the agent-access route ("open a data domain to agents").

The record of who opened a namespace in the console must not outlive a change of the
open set made by another way: the state would then name that person for an opening they
did not make. The rule: a record stands only while the open set was last changed
through the console; after a change by another way nobody is named.

The chain is the one ``test_agent_access.py`` drives: the real authorizer, the real
API-authentication wrapper, the real handler, moto's table.
"""

from __future__ import annotations

from typing import Any

import pytest

from . import test_agent_access as chain

pytestmark = pytest.mark.unit

# The fixture of the chain: the tables, the roles and the environment of ``test_agent_access.py``.
world = chain.world

NS, OTHER = chain.NS, chain.OTHER
_ask, _owner, _control_key = chain._ask, chain._owner, chain._control_key
_CONTROL_TABLE = chain._CONTROL_TABLE

_OPERATOR = "arn:aws:sts::123456789012:assumed-role/Admin/operator"


def _operator_sets(client, namespaces: list[str], at: int) -> None:
    """What the identity provider's initializer writes (``set-service-identity-namespaces``).

    ``coa/idp/init/handler.py`` sets ``namespaces``, ``namespacesSetAt`` and
    ``namespacesSetBy`` and nothing else: it does not know ``namespaceOpenings``.
    """
    if namespaces:
        client.update_item(
            TableName=_CONTROL_TABLE,
            Key=_control_key(),
            UpdateExpression="SET namespaces = :n, namespacesSetAt = :at, namespacesSetBy = :by",
            ExpressionAttributeValues={":n": {"SS": namespaces}, ":at": {"N": str(at)}, ":by": {"S": _OPERATOR}},
        )
    else:
        client.update_item(
            TableName=_CONTROL_TABLE,
            Key=_control_key(),
            UpdateExpression="SET namespacesSetAt = :at, namespacesSetBy = :by REMOVE namespaces",
            ExpressionAttributeValues={":at": {"N": str(at)}, ":by": {"S": _OPERATOR}},
        )


def _state(namespace_id: str, **who: Any) -> dict[str, Any]:
    status, body = _ask("GET", namespace_id, **who)
    assert status == 200, body
    return body["agentAccess"]


def _records(client) -> dict[str, Any]:
    return (chain._control(client).get("namespaceOpenings") or {}).get("M", {})


def test_a_namespace_an_operator_reopened_is_not_shown_as_opened_in_the_console(world):
    """Console opens NS; an operator takes it out of the list and later puts it back.

    The record of the console opening stays in ``namespaceOpenings`` (the initializer
    does not clear it). It is not shown: the state names what the operator stated.
    """
    assert _ask("PUT", NS, **_owner())[0] == 200
    _operator_sets(world, [OTHER], 1767225600)
    assert _state(NS, **_owner())["open"] is False
    _operator_sets(world, [NS, OTHER], 1767312000)

    state = _state(NS, **_owner())
    assert state["open"] is True
    assert state["openedVia"] == "OPERATOR"
    assert state["openedBy"] == _OPERATOR
    assert state["openedAt"] == "2026-01-02T00:00:00Z"


def test_a_record_stands_while_the_set_is_only_changed_in_the_console(world):
    """The ordinary case is untouched: two people open two namespaces, each is named for their own."""
    assert _ask("PUT", NS, **_owner())[0] == 200
    assert _ask("PUT", OTHER, person=chain._person("admin@example.com", "sub-admin"), **chain._ADMIN)[0] == 200
    first, second = _state(NS, **_owner()), _state(OTHER, **chain._ADMIN)
    assert (first["openedVia"], first["openedBy"]) == ("CONSOLE", "owner@example.com")
    assert (second["openedVia"], second["openedBy"]) == ("CONSOLE", "admin@example.com")


def test_after_any_change_by_another_way_nobody_from_the_console_is_named(world):
    """Even when the operator's list still holds the namespace: whether it left in between cannot be known."""
    assert _ask("PUT", NS, **_owner())[0] == 200
    _operator_sets(world, [NS, OTHER], 1767312000)
    for namespace_id in (NS, OTHER):
        state = _state(namespace_id, **chain._ADMIN)
        assert (state["openedVia"], state["openedBy"]) == ("OPERATOR", _OPERATOR), namespace_id
    assert "owner@example.com" not in str(_state(NS, **_owner()))


def test_the_next_console_change_drops_the_records_that_no_longer_stand(world):
    """Console opens NS, an operator rewrites the list, then the console opens OTHER.

    The last writer is the console again, so the stale record of NS would be shown
    again if it were carried over. It is not: the write keeps only what still stood
    when it read the item, and NS is then "not opened here", with nobody and no time named.
    """
    assert _ask("PUT", NS, **_owner())[0] == 200
    _operator_sets(world, [], 1767225600)
    _operator_sets(world, [NS], 1767312000)
    assert sorted(_records(world)) == [NS]  # the initializer left the record behind

    assert _ask("PUT", OTHER, person=chain._person("admin@example.com", "sub-admin"), **chain._ADMIN)[0] == 200
    assert sorted(_records(world)) == [OTHER]
    state = _state(NS, **_owner())
    assert state["open"] is True and state["openedVia"] == "OPERATOR"
    assert "openedBy" not in state and "openedAt" not in state
    assert _state(OTHER, **chain._ADMIN)["openedBy"] == "admin@example.com"


def test_a_change_by_another_way_between_the_read_and_the_write_is_not_written_over(world, monkeypatch):
    """The set is the same after the operator's two changes as before them, so a condition on
    the set alone would pass and carry the stale record of NS into a console-marked item."""
    import coa_control_plane.agent_access.handler as target

    assert _ask("PUT", NS, **_owner())[0] == 200
    real_write = target._write
    interfered: list[int] = []

    def write(*arguments: Any) -> int:
        if not interfered:
            interfered.append(1)
            _operator_sets(world, [], 1767225600)  # out ...
            _operator_sets(world, [NS], 1767312000)  # ... and back in: the same set as was read
        return real_write(*arguments)

    monkeypatch.setattr(target, "_write", write)
    assert _ask("PUT", OTHER, person=chain._person("admin@example.com", "sub-admin"), **chain._ADMIN)[0] == 200
    assert interfered and chain._open_ids(world) == sorted([NS, OTHER])
    assert sorted(_records(world)) == [OTHER]
    state = _state(NS, **_owner())
    assert state["openedVia"] == "OPERATOR" and "owner@example.com" not in str(state)


@pytest.mark.parametrize(
    "kind",
    ["another way, a later second", "another way, the same second", "the same console writer, a later second"],
)
def test_a_change_of_who_or_when_between_the_read_and_the_write_sends_it_back_to_read_again(world, monkeypatch, kind):
    """The set itself is left as it was read; only who last changed it, or when, differs."""
    import coa_control_plane.agent_access.handler as target

    assert _ask("PUT", NS, **_owner())[0] == 200
    before = chain._control(world)
    by = _OPERATOR if kind.startswith("another way") else before["namespacesSetBy"]["S"]
    at = int(before["namespacesSetAt"]["N"]) + (0 if "same second" in kind else 5)
    real_write = target._write
    writes: list[int] = []

    def write(*arguments: Any) -> int:
        writes.append(1)
        if len(writes) == 1:
            world.update_item(
                TableName=_CONTROL_TABLE,
                Key=_control_key(),
                UpdateExpression="SET namespacesSetAt = :at, namespacesSetBy = :by",
                ExpressionAttributeValues={":at": {"N": str(at)}, ":by": {"S": by}},
            )
        return real_write(*arguments)

    monkeypatch.setattr(target, "_write", write)
    assert _ask("PUT", OTHER, person=chain._person("admin@example.com", "sub-admin"), **chain._ADMIN)[0] == 200
    assert len(writes) == 2, "the first write was made on an item that had changed"
    assert chain._open_ids(world) == sorted([NS, OTHER])
    if kind.startswith("another way"):
        assert sorted(_records(world)) == [OTHER]
        assert "owner@example.com" not in str(_state(NS, **_owner()))


def test_records_in_an_item_that_names_no_last_writer_are_not_shown(world):
    """Written straight into the table, or left behind without the mark: nobody is named."""
    world.update_item(
        TableName=_CONTROL_TABLE,
        Key=_control_key(),
        UpdateExpression="SET namespaces = :n, namespaceOpenings = :o",
        ExpressionAttributeValues={
            ":n": {"SS": [NS]},
            ":o": {"M": {NS: {"M": {"by": {"S": "owner@example.com"}, "sub": {"S": "s"}, "at": {"N": "1767225600"}}}}},
        },
    )
    state = _state(NS, **_owner())
    assert state["open"] is True and state["openedVia"] == "OPERATOR"
    assert "openedBy" not in state and "openedAt" not in state


# ── Ids of deleted namespaces leave the open set with the next opening ─────────────────────

_GONE = [f"cccccccc-cccc-4ccc-8ccc-{index:012d}" for index in range(10)]
_THIRD = "55555555-5555-4555-8555-555555555555"
_ADMIN_PERSON = {"person": chain._person("admin@example.com", "sub-admin"), **chain._ADMIN}


def _left_in_the_set(client, namespaces: list[str]) -> None:
    """The open set as it is after namespaces in it were deleted: nobody wrote the set since."""
    client.update_item(
        TableName=_CONTROL_TABLE,
        Key=_control_key(),
        UpdateExpression="SET namespaces = :n",
        ExpressionAttributeValues={":n": {"SS": namespaces}},
    )


def _lines(logs: list[dict[str, Any]], event: str) -> list[dict[str, Any]]:
    return [line for line in logs if line["event"] == event]


def test_ten_ids_of_deleted_namespaces_do_not_stop_an_opening_and_their_removal_is_on_record(world):
    import structlog

    _left_in_the_set(world, _GONE)
    with structlog.testing.capture_logs() as logs:
        status, body = _ask("PUT", NS, **_owner())
    assert status == 200, body
    assert chain._open_ids(world) == [NS]
    assert body["agentAccess"]["openCount"] == 1
    (swept,) = _lines(logs, "agent_access_swept")
    assert swept["removed"] == sorted(_GONE)
    assert swept["reasons"] == dict.fromkeys(_GONE, "not_found")
    assert (swept["with_opening_of"], swept["by_sub"], swept["by_email"]) == (NS, "sub-owner", "owner@example.com")
    (changed,) = _lines(logs, "agent_access_changed")
    assert changed["previous"] == sorted(_GONE) and changed["namespaces"] == [NS]


@pytest.mark.parametrize("status", ["DELETING", "DELETED", "DELETE_FAILED"])
def test_a_namespace_whose_deletion_was_asked_for_is_taken_out_with_the_next_opening(world, status):
    import structlog

    chain._namespace(world, _THIRD, status)
    _left_in_the_set(world, [_THIRD])
    with structlog.testing.capture_logs() as logs:
        assert _ask("PUT", NS, **_owner())[0] == 200
    assert chain._open_ids(world) == [NS]
    assert _lines(logs, "agent_access_swept")[0]["reasons"] == {_THIRD: status}


@pytest.mark.parametrize("status", ["ACTIVE", "ARCHIVED", "SOMETHING_NEW", "", None])
def test_a_namespace_that_is_not_known_to_be_deleted_stays_open(world, status):
    """An archived namespace can still be queried, and closing it is for its owner to decide -
    not a side effect of somebody else's opening. A state this function does not know is left alone."""
    import structlog

    chain._namespace(world, _THIRD, status or "x")
    if not status:
        world.update_item(
            TableName=chain._NAMESPACES_TABLE,
            Key={"PK": {"S": f"NS#{_THIRD}"}, "SK": {"S": "METADATA"}},
            UpdateExpression="SET #s = :s" if status == "" else "REMOVE #s",
            ExpressionAttributeNames={"#s": "status"},
            **({"ExpressionAttributeValues": {":s": {"S": ""}}} if status == "" else {}),
        )
    _left_in_the_set(world, [_THIRD])
    with structlog.testing.capture_logs() as logs:
        assert _ask("PUT", NS, **_owner())[0] == 200
    assert chain._open_ids(world) == sorted([NS, _THIRD])
    assert _lines(logs, "agent_access_swept") == []


def test_a_namespace_that_cannot_be_read_is_left_in_place_and_counted(world, monkeypatch):
    """ "Could not be read" is not "does not exist": the id stays, and at the limit the opening is refused."""
    import coa_control_plane.agent_access.handler as target

    for namespace_id in _GONE[:9]:
        chain._namespace(world, namespace_id)
    _left_in_the_set(world, _GONE)  # nine that exist, and one whose record cannot be read
    real = target._namespace_record

    def read(namespace_id: str) -> dict[str, Any] | None:
        if namespace_id == _GONE[9]:
            raise target._Answer(503, "The namespace cannot be read right now; try again", "namespace_unreadable")
        return real(namespace_id)

    monkeypatch.setattr(target, "_namespace_record", read)
    status, body = _ask("PUT", NS, **_owner())
    assert status == 409 and "limit" in body["message"]
    assert chain._open_ids(world) == sorted(_GONE)


def test_nothing_is_taken_out_by_a_read_a_closing_a_repeated_opening_or_a_refused_one(world):
    _left_in_the_set(world, [NS, _GONE[0]])
    before = chain._control(world)
    assert _state(NS, **_owner())["openCount"] == 2
    assert _ask("PUT", NS, **_owner())[0] == 200  # already open: nothing is written
    assert _ask("PUT", chain.ARCHIVED, **_owner(chain.ARCHIVED))[0] == 409  # not ACTIVE
    assert _ask("PUT", OTHER, roles=[{"role": "data-analyst", "resourceUID": OTHER}])[0] == 403
    assert chain._control(world) == before
    import structlog

    with structlog.testing.capture_logs() as logs:
        assert _ask("DELETE", NS, **_owner())[0] == 200
    assert chain._open_ids(world) == [_GONE[0]]
    # ... and the closing says nothing about ids it did not take out
    assert _lines(logs, "agent_access_swept") == []


def test_the_records_of_the_ids_taken_out_go_and_the_others_stay(world):
    assert _ask("PUT", NS, **_owner())[0] == 200
    assert _ask("PUT", OTHER, **_ADMIN_PERSON)[0] == 200
    chain._namespace(world, OTHER, "DELETED")
    chain._namespace(world, _THIRD)
    assert _ask("PUT", _THIRD, **_ADMIN_PERSON)[0] == 200
    assert chain._open_ids(world) == sorted([NS, _THIRD])
    assert sorted(_records(world)) == sorted([NS, _THIRD])
    assert _state(NS, **_owner())["openedBy"] == "owner@example.com"
