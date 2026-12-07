# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A person's grants end with their account, and an address is handed on without any.

The case: an administrator deletes an account, somebody else applies under the same login
name, is approved with nothing ticked, and would hold the former holder's role from the
first sign-in — a grant names a person by the address their token carries, and the
address follows the login name.

So the identity stack's functions ask the grants function, invoked directly, to take the
grants back (``account_grants``). Here the grants are written by the real grant
handlers and the answer is read through the real authorizer, as in
``test_namespace_creator_role``.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from coa_control_plane.grants import account_grants, grants_handler

from .test_namespace_creator_role import ADMIN, ALICE, BOB, CAROL, World, world  # noqa: F401  (world: fixture)

pytestmark = pytest.mark.unit

NS_GRANTS = "/namespaces/{namespaceId}/grants"


def _ask(action: str = account_grants.REVOKE_ACTION, **request: Any) -> dict[str, Any]:
    """The identity stack's function invoking the account-grants function: no route, no token."""
    return account_grants.handler({"action": action, **request}, None)


def _revoke(*principals: str, sole_owner: str = "refuse") -> dict[str, Any]:
    return _ask(principals=list(principals), soleOwner=sole_owner, by="local-admin")


def _told(grants: list[dict[str, Any]]) -> list[tuple[str, str, bool]]:
    """What an answer says of each grant: its namespace ("" for a platform grant), role, narrowed or not."""
    return sorted((g.get("namespaceId", ""), g["role"], g["restricted"]) for g in grants)


def _grant(world: World, namespace: str, to: str, role: str, kind: str = "User", **more: Any) -> None:  # noqa: F811
    status, body = world.call(
        ADMIN,
        "POST",
        NS_GRANTS,
        {"namespaceId": namespace},
        body={"principalType": kind, "principalId": to, "role": role, **more},
    )
    assert status == 201, body


def _grants_in(world: World, namespace: str) -> set[tuple[str, str]]:  # noqa: F811
    status, body = world.call(ADMIN, "GET", NS_GRANTS, {"namespaceId": namespace})
    assert status == 200, body
    return {(grant["principalId"], grant["role"]) for grant in body["grants"]}


def _platform_grants(world: World) -> set[tuple[str, str]]:  # noqa: F811
    status, body = world.call(ADMIN, "GET", "/grants")
    assert status == 200, body
    return {(grant["principalId"], grant["role"]) for grant in body["grants"]}


@pytest.fixture()
def finance(world: World) -> str:  # noqa: F811
    """Bob owns ``finance``. Carol holds the creator role and reads ``finance``, narrowed to one table."""
    namespace = world.created(ADMIN, "finance", owner=BOB)
    assert world.grant_platform_role(CAROL, "namespace-creator")[0] == 201
    _grant(world, namespace, CAROL, "data-analyst", tableAllowlist=["orders"])
    return namespace


# ── the account ends: so do its grants ──────────────────────────────────────────────────


def test_everything_granted_to_the_person_is_taken_back_and_the_address_holds_nothing(world: World, finance: str):  # noqa: F811
    assert world.allowed(CAROL, "GET", "/namespaces")
    assert world.allowed(CAROL, "GET", "/namespaces/{namespaceId}", {"namespaceId": finance})

    answer = _revoke(CAROL, "sub-of-carol")

    assert (answer["revoked"], answer["found"], answer["soleOwnerOf"]) == (2, 2, [])
    assert _told(answer["grants"]) == [("", "namespace-creator", False), (finance, "data-analyst", True)]
    # Whoever holds the address next — the same login name, approved again — holds nothing.
    assert not world.allowed(CAROL, "GET", "/namespaces")
    assert not world.allowed(CAROL, "GET", "/namespaces/{namespaceId}", {"namespaceId": finance})
    assert (CAROL, "namespace-creator") not in _platform_grants(world)
    assert _grants_in(world, finance) == {(BOB, "namespace-owner")}


def test_the_address_is_matched_as_the_grant_handlers_key_it(world: World, finance: str):  # noqa: F811
    assert _revoke("  Carol@Example.COM ")["revoked"] == 2


def test_a_grant_made_to_the_provider_s_id_of_the_account_goes_as_well(world: World, finance: str):  # noqa: F811
    _grant(world, finance, "5f0c0f6e-1111-4222-8333-000000000001", "data-steward")
    answer = _revoke(CAROL, "5f0c0f6e-1111-4222-8333-000000000001")
    assert answer["revoked"] == 3
    assert _grants_in(world, finance) == {(BOB, "namespace-owner")}


def test_nobody_else_s_grant_and_no_group_s_grant_is_touched(world: World, finance: str):  # noqa: F811
    _grant(world, finance, ALICE, "data-analyst")
    # a group named like the person's address: a group's grant is the group's
    _grant(world, finance, CAROL, "data-steward", kind="Group")
    assert world.grant_platform_role(ALICE, "platform-viewer")[0] == 201

    _revoke(CAROL)

    assert _grants_in(world, finance) == {
        (BOB, "namespace-owner"),
        (ALICE, "data-analyst"),
        (CAROL, "data-steward"),  # the group's
    }
    assert _platform_grants(world) == {(ADMIN, "platform-admin"), (ALICE, "platform-viewer")}


def test_asking_again_finds_nothing(world: World, finance: str):  # noqa: F811
    _revoke(CAROL)
    assert _revoke(CAROL) == {"revoked": 0, "found": 0, "soleOwnerOf": [], "grants": []}


def test_each_removal_is_one_the_api_s_own_revocation_makes(world: World, finance: str):  # noqa: F811
    """The grants go through the handlers of the two DELETE routes, so the authorizer is told
    at once, as for a revocation an administrator makes on a page."""
    with (
        patch("coa_control_plane.grants.delete_handler.advance_cache_version") as namespace_grant,
        patch("coa_control_plane.grants.delete_platform_grant_handler.advance_cache_version") as platform_grant,
    ):
        _revoke(CAROL)
    assert namespace_grant.call_count == 1
    assert platform_grant.call_count == 1


def test_a_grant_that_cannot_be_removed_fails_the_request_and_the_rest_is_still_removed(world: World, finance: str):  # noqa: F811
    with (
        patch.object(account_grants, "delete_platform_handler", return_value={"statusCode": 500}),
        pytest.raises(RuntimeError, match="1 of 2 grants could not be revoked"),
    ):
        _revoke(CAROL)
    assert (CAROL, "namespace-creator") in _platform_grants(world)
    assert _grants_in(world, finance) == {(BOB, "namespace-owner")}
    # asking again finishes it
    assert _revoke(CAROL)["revoked"] == 1
    assert (CAROL, "namespace-creator") not in _platform_grants(world)


# ── a namespace keeps an owner ──────────────────────────────────────────────────────────


def test_the_only_owner_of_a_namespace_keeps_every_grant_and_the_namespaces_are_named(world: World, finance: str):  # noqa: F811
    assert world.grant_platform_role(BOB, "platform-viewer")[0] == 201
    other = world.created(ADMIN, "sales", owner=BOB)

    answer = _revoke(BOB)

    assert answer == {"revoked": 0, "found": 3, "soleOwnerOf": sorted([finance, other]), "grants": []}
    assert (BOB, "namespace-owner") in _grants_in(world, finance)
    assert (BOB, "platform-viewer") in _platform_grants(world)


@pytest.mark.parametrize("kind", ["User", "Group"])
def test_once_somebody_else_owns_it_too_the_grants_go(world: World, finance: str, kind: str):  # noqa: F811
    _grant(world, finance, ALICE if kind == "User" else "finance-leads", "namespace-owner", kind=kind)
    answer = _revoke(BOB)
    assert (answer["revoked"], answer["soleOwnerOf"]) == (1, [])
    assert (BOB, "namespace-owner") not in _grants_in(world, finance)


def test_another_role_of_somebody_else_is_not_an_owner(world: World, finance: str):  # noqa: F811
    _grant(world, finance, ALICE, "namespace-maintainer")
    assert _revoke(BOB)["soleOwnerOf"] == [finance]


def test_the_same_person_under_their_other_name_is_not_another_owner(world: World, finance: str):  # noqa: F811
    _grant(world, finance, "sub-of-bob", "namespace-owner")
    assert _revoke(BOB, "sub-of-bob")["soleOwnerOf"] == [finance]


def test_an_address_nobody_holds_any_more_has_no_account_to_keep(world: World, finance: str):  # noqa: F811
    answer = _revoke(BOB, sole_owner="allow")
    assert (answer["revoked"], answer["soleOwnerOf"]) == (1, [])
    assert _grants_in(world, finance) == {(CAROL, "data-analyst")}


# ── who else owns: asked before an account ends ─────────────────────────────────────────


def _other_owners(*principals: str) -> dict[str, list[tuple[str, str]]]:
    answer = _ask(account_grants.OWNERS_ACTION, principals=list(principals))
    return {
        entry["namespaceId"]: sorted((o["principalType"], o["principalId"]) for o in entry["otherOwners"])
        for entry in answer["owned"]
    }


def test_the_other_owner_grants_are_named_so_that_the_caller_can_tell_whether_they_are_anybody(
    world: World,  # noqa: F811
    finance: str,
):
    """An owner grant is "another owner" only when it names somebody: not an address no
    account holds any more, not a group nobody is in. Whether a grant
    names somebody is the identity provider's to say, so the function that ends the account
    asks who else owns each namespace first and refuses by itself (idp/init/grants.py)."""
    sales = world.created(ADMIN, "sales", owner=BOB)
    _grant(world, finance, "gone@platform.invalid", "namespace-owner")
    _grant(world, finance, "a-group-nobody-is-in", "namespace-owner", kind="Group")
    _grant(world, finance, ALICE, "namespace-maintainer")  # not an owner
    before = _grants_in(world, finance)

    assert _other_owners(BOB) == {
        finance: [("Group", "a-group-nobody-is-in"), ("User", "gone@platform.invalid")],
        sales: [],
    }
    # somebody who owns nothing, and reading changes nothing
    assert _other_owners(CAROL) == {}
    assert _grants_in(world, finance) == before
    # the function's own refusal stays the floor under it: no other owner grant at all
    assert _revoke(BOB)["soleOwnerOf"] == [sales]


def test_the_same_person_under_their_other_name_is_not_listed_as_another_owner(world: World, finance: str):  # noqa: F811
    _grant(world, finance, "sub-of-bob", "namespace-owner")
    assert _other_owners(BOB, "sub-of-bob") == {finance: []}


@pytest.mark.parametrize("request_", [{}, {"principals": []}, {"principals": [BOB], "soleOwner": "allow"}])
def test_a_malformed_question_about_owners_is_refused(world: World, request_: dict[str, Any]):  # noqa: F811
    with pytest.raises(ValueError):
        _ask(account_grants.OWNERS_ACTION, **request_)


# ── the inventory ───────────────────────────────────────────────────────────────────────


def test_the_inventory_lists_every_person_s_grants_and_no_group_s(world: World, finance: str):  # noqa: F811
    _grant(world, finance, "finance-leads", "data-steward", kind="Group")
    answer = _ask(account_grants.LIST_ACTION)
    assert answer["truncated"] is False
    listed = {entry["principalId"]: _told(entry["grants"]) for entry in answer["principals"]}
    assert listed == {
        ADMIN: [("", "platform-admin", False)],
        BOB: [(finance, "namespace-owner", False)],
        CAROL: [("", "namespace-creator", False), (finance, "data-analyst", True)],
    }
    # reading changes nothing
    assert len(_grants_in(world, finance)) == 3


# ── who can ask ─────────────────────────────────────────────────────────────────────────


def test_no_api_request_reaches_it(world: World, finance: str):  # noqa: F811
    """The grants API does not know the actions, and the function that does answers nothing
    that came through an API: a proxy event names a method, a route and a request context,
    and what a caller writes is inside ``body``."""
    request = {"action": account_grants.REVOKE_ACTION, "principals": [CAROL], "soleOwner": "allow"}
    # the API's router, asked by a platform administrator in every way a request can carry it
    for method, resource in (("POST", "/grants"), ("GET", "/grants"), ("DELETE", "/grants/{grantId}")):
        world.call(ADMIN, method, resource, {"grantId": "x"}, body=request, query={"action": request["action"]})
    assert grants_handler.handler(request, None)["statusCode"] == 404
    assert (
        grants_handler.handler({"httpMethod": "POST", "resource": "/account-grants", **request}, None)["statusCode"]
        == 404
    )
    # the function itself, handed a proxy event
    for marks in ({"httpMethod": "POST"}, {"resource": "/grants"}, {"requestContext": {}}):
        assert not account_grants.is_direct_request({**marks, **request})
        with pytest.raises(ValueError, match="not an account-grants request"):
            account_grants.handler({**marks, **request}, None)
    assert (CAROL, "namespace-creator") in _platform_grants(world)
    assert (CAROL, "data-analyst") in _grants_in(world, finance)


@pytest.mark.parametrize(
    "request_",
    [
        {"principals": [], "soleOwner": "refuse"},
        {"principals": "carol@example.com", "soleOwner": "refuse"},
        {"principals": [""], "soleOwner": "refuse"},
        {"principals": ["a@example.com"] * 5, "soleOwner": "refuse"},
        {"principals": [CAROL]},
        {"principals": [CAROL], "soleOwner": "maybe"},
        {"principals": [CAROL], "soleOwner": "allow", "groups": ["Admin"]},
    ],
)
def test_a_malformed_request_removes_nothing(world: World, finance: str, request_: dict[str, Any]):  # noqa: F811
    with pytest.raises(ValueError):
        _ask(**request_)
    assert (CAROL, "data-analyst") in _grants_in(world, finance)


def test_an_unknown_action_is_not_this_module_s(world: World):  # noqa: F811
    with pytest.raises(ValueError, match="not an account-grants request"):
        account_grants.handler({"action": "delete-everything"}, None)
