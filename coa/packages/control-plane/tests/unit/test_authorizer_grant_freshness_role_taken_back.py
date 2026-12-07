# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Where a role that was taken back could still be allowed.

Two windows around the settling time, and the same gap on the giving side: a
request whose path names no namespace, and an index that is behind for longer
than the settling time. Each test states "a role just taken back is not in
force on the person's next request" for one of them; its assertion message
says what goes wrong while the window is open.
"""

from __future__ import annotations

import pytest

from .test_authorizer_grant_freshness import Warm, warm  # noqa: F401  (warm: fixture)
from .test_namespace_creator_role import ADMIN, BOB, CAROL, world  # noqa: F401  (world: fixture)

pytestmark = pytest.mark.unit

_SOURCES = "/namespaces/{namespaceId}/sources"


@pytest.mark.parametrize("resource", ["/namespaces", "/roles", "/system-health"])
def test_the_only_role_taken_back_closes_the_routes_without_a_namespace_although_the_index_still_shows_it(
    warm: Warm,  # noqa: F811
    resource: str,
):
    """While settling only the platform's partition and the path's namespace are confirmed from the table.

    A request whose path names no namespace is decided on the index's word for
    every namespace grant; ``list`` asks only "holds any role", so the grant the
    index still shows keeps these three routes open.
    """
    finance = warm.world.created(ADMIN, "finance", owner=BOB)
    grant_id = warm.give(CAROL, "data-analyst", finance)
    assert warm.allowed(CAROL, "GET", resource)
    warm.hold_the_index()

    warm.take_back(grant_id, finance)

    assert not warm.allowed(CAROL, "GET", resource), (
        f"GET {resource} is still allowed after Carol's only role was taken back: no namespace in the path, "
        "so the grant the index still shows was not confirmed against the table"
    )


def test_a_role_taken_back_stays_refused_when_the_index_is_slower_than_the_settling_time(warm: Warm):  # noqa: F811
    """After the settling time the index is taken at its word again, and its answer is kept for the cache's 60 s.

    So with an index that is behind for longer than 5 s the role is refused for
    5 s and then allowed again, for up to another minute unless the counter
    moves (the stream's advance usually comes before the 5 s are over, not after).
    """
    finance = warm.world.created(ADMIN, "finance", owner=BOB)
    grant_id = warm.give(CAROL, "data-steward", finance)
    assert warm.allowed(CAROL, "POST", _SOURCES, namespaceId=finance)
    warm.hold_the_index()
    warm.take_back(grant_id, finance)
    assert not warm.allowed(CAROL, "POST", _SOURCES, namespaceId=finance)

    warm.after_the_settling_time()  # ...and the index still shows the grant

    assert not warm.allowed(CAROL, "POST", _SOURCES, namespaceId=finance), (
        "a role refused while settling is allowed again once the settling time is over, "
        "because the index still shows the grant; the answer is then kept for the role cache's time"
    )


def test_a_namespace_role_just_given_opens_the_routes_without_a_namespace(warm: Warm):  # noqa: F811
    """The same gap on the giving side (not a revocation window).

    Somebody whose first role is a namespace role (an owner an administrator
    created a namespace for, a new analyst) opens the console: its first request
    is ``GET /namespaces``.
    """
    finance = warm.world.created(ADMIN, "finance", owner=BOB)
    assert not warm.allowed(CAROL, "GET", "/namespaces")
    warm.hold_the_index()

    warm.give(CAROL, "data-analyst", finance)

    assert warm.allowed(CAROL, "GET", "/namespaces"), (
        "GET /namespaces is refused to somebody who was just given their first role, a namespace role: "
        "no namespace in the path, so the grant the index does not show yet was not read from the table"
    )
