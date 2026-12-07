# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""What a caller with little permission makes the authorizer read.

Each test states a bound on the reads and fails when it is not kept; the failure
message carries the measured number. The harness is the one of
``test_authorizer_grant_freshness`` (the real authorizer and handlers, DynamoDB
by moto, an authorizer that remembers, every read of the grants table noted).

The states, for a principal with K keys (their name, each group, the token
subject when it differs), grants table only:

* remembered: 0 reads;
* not remembered, not settling: K index queries, once;
* settling (5 s after this function saw the counter move): K index queries plus
  K consistent table queries (platform), plus K more when the path names a
  namespace; on every request, of every principal, in every function that saw
  the move.
"""

from __future__ import annotations

import pytest
from coa_common import idempotency
from coa_control_plane.grants.grant_id import encode_grant_id

from .test_authorizer_grant_freshness import (  # noqa: F401  (warm: fixture)
    _NAMESPACE,
    _NAMESPACE_GRANT,
    _NAMESPACE_GRANTS,
    Warm,
    _version,
    warm,
)
from .test_namespace_creator_role import ADMIN, ALICE, BOB, CAROL, world  # noqa: F401  (world: fixture)

pytestmark = pytest.mark.unit

# One lookup of a principal with two keys (name, token subject) while settling:
# 2 index queries + 2 platform partitions + 2 namespace partitions.
_ONE_LOOKUP = 6
_REQUESTS = 20


def _a_grant_that_is_not_there(namespace_id: str) -> str:
    return encode_grant_id(f"Namespace::{namespace_id}#User::nobody@example.com", "ROLE#data-analyst")


def _alice_owns_a_namespace(warm: Warm) -> str:  # noqa: F811
    """Alice holds the lowest platform role, namespace-creator, and has used it once."""
    warm.make_creator(ALICE)
    return warm.world.created(ALICE, "sales")


# ── which requests move the counter, and what they cost their sender ────────────────────


def test_removing_a_grant_that_is_not_there_does_not_move_the_counter(warm: Warm):  # noqa: F811
    """``DELETE …/grants/{grantId}`` answers 200 whether or not the grant existed, and 200 advances.

    One DeleteItem of nothing: no grant changes, the stream sees no record, no
    grant list shows anything. Such a request must have no effect on
    the authorizer at all.
    """
    sales = _alice_owns_a_namespace(warm)
    before = _version(warm.world)

    status, body = warm.world.call(
        ALICE, "DELETE", _NAMESPACE_GRANT, {"namespaceId": sales, "grantId": _a_grant_that_is_not_there(sales)}
    )

    assert status in (200, 404), body
    assert _version(warm.world) == before, "a removal that removed nothing advanced the authorizer's counter"


def test_a_replayed_create_does_not_move_the_counter(warm: Warm, monkeypatch):  # noqa: F811
    """A ``clientToken`` seen before: the stored 201 is replayed, nothing is written, and 201 advances."""
    table = "test-idempotency"
    warm.world.client.create_table(
        TableName=table,
        KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "PK", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    monkeypatch.setenv(idempotency.IDEMPOTENCY_TABLE_ENV, table)
    idempotency.reset_store_cache()
    try:
        sales = _alice_owns_a_namespace(warm)
        request = {"principalType": "User", "principalId": CAROL, "role": "data-analyst", "clientToken": "review-1"}
        first, body = warm.world.call(ALICE, "POST", _NAMESPACE_GRANTS, {"namespaceId": sales}, body=request)
        assert first == 201, body
        before = _version(warm.world)

        again, body = warm.world.call(ALICE, "POST", _NAMESPACE_GRANTS, {"namespaceId": sales}, body=request)

        assert again == 201, body
        assert _version(warm.world) == before, "a replayed create, which wrote nothing, advanced the counter"
    finally:
        idempotency.reset_store_cache()


# ── what one such request buys ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("who", [BOB, CAROL], ids=["an-owner-who-is-allowed", "a-member-who-is-refused"])
def test_one_request_of_a_namespace_owner_does_not_make_everybody_read_on_every_request(warm: Warm, who: str):  # noqa: F811
    """Alice sends one request about her own namespace; Bob and Carol, whose grants nobody touched, pay for it.

    The bound: the same request (it changes no grant) costs them nothing; a real
    grant write costs each principal one index lookup per function, after the stream.
    """
    finance = warm.world.created(ADMIN, "finance", owner=BOB)
    sales = _alice_owns_a_namespace(warm)
    warm.after_the_settling_time()
    expected = who == BOB
    assert warm.allowed(who, "GET", _NAMESPACE, namespaceId=finance) is expected
    warm.grant_reads()
    for _ in range(_REQUESTS):
        assert warm.allowed(who, "GET", _NAMESPACE, namespaceId=finance) is expected
    assert warm.grant_reads() == [], "not settling: served from memory"

    status, body = warm.world.call(
        ALICE, "DELETE", _NAMESPACE_GRANT, {"namespaceId": sales, "grantId": _a_grant_that_is_not_there(sales)}
    )
    assert status in (200, 404), body
    warm.grant_reads()  # Alice's own lookup is not counted

    for _ in range(_REQUESTS):
        assert warm.allowed(who, "GET", _NAMESPACE, namespaceId=finance) is expected
    reads = warm.grant_reads()
    assert len(reads) <= _ONE_LOOKUP, (
        f"{len(reads)} reads of the grants table for {_REQUESTS} requests of {who} "
        f"({reads.count('table-consistent')} of them consistent table queries) after one request of somebody else"
    )


def test_a_function_that_just_started_remembers_what_it_resolved(warm: Warm, monkeypatch):  # noqa: F811
    """A new function instance has seen version 0, so the first counter read is "a move": it starts settling.

    Anybody with a token can make new instances start (concurrent requests);
    each would then read the table on every request for its first seconds. The
    bound: one index lookup per principal, then memory.
    """
    import coa_control_plane.authorization.handler as authorizer

    finance = warm.world.created(ADMIN, "finance", owner=BOB)
    assert _version(warm.world) > 0
    # A function instance that has just been started: nothing seen, nothing remembered.
    monkeypatch.setattr(authorizer, "_local_cache_version", 0)
    monkeypatch.setattr(authorizer, "_settle_until", 0.0)
    authorizer._roles_cache.clear()
    authorizer._column_restricted_cache.clear()
    warm.grant_reads()

    for _ in range(_REQUESTS):
        assert warm.allowed(BOB, "GET", _NAMESPACE, namespaceId=finance)

    reads = warm.grant_reads()
    assert len(reads) <= _ONE_LOOKUP, f"{len(reads)} reads of the grants table for {_REQUESTS} requests of one person"
