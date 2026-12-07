# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Two parts of grant freshness that no test of ``test_authorizer_grant_freshness`` pins.

Each test here fails when the part it names is taken out, which the tests of that
file do not:

* ``cleanup.delete_role_mappings`` without its ``advance_cache_version`` call:
  the tests of that file pass, among them
  ``test_the_grants_of_a_deleted_namespace_stop_on_the_next_request`` (the create
  in its set-up moved the counter less than 5 s earlier, so the table read of the
  settling time decides it, not the pipeline's advance);
* an entry resolved while settling kept for the cache's usual time instead of
  born expired: ``test_what_was_resolved_while_settling_is_not_kept_past_it``
  passes, because the last request it sends while settling is about the
  namespace the grant was removed from, and that entry is right.
"""

from __future__ import annotations

import pytest

from .test_authorizer_grant_freshness import _NAMESPACE, Warm, _version, warm  # noqa: F401  (warm: fixture)
from .test_namespace_creator_role import ADMIN, BOB, CAROL, world  # noqa: F401  (world: fixture)

pytestmark = pytest.mark.unit


def test_the_deletion_pipeline_advances_the_counter_when_it_has_removed_a_namespaces_grants(warm: Warm):  # noqa: F811
    from coa_control_plane.namespace import cleanup

    finance = warm.world.created(ADMIN, "finance", owner=BOB)
    before = _version(warm.world)

    cleanup.delete_role_mappings(finance)

    assert _version(warm.world) == before + 1


def test_the_grants_of_a_deleted_namespace_stop_in_a_function_that_was_not_settling(warm: Warm):  # noqa: F811
    from coa_control_plane.namespace import cleanup

    finance = warm.world.created(ADMIN, "finance", owner=BOB)
    warm.after_the_settling_time()
    assert warm.allowed(BOB, "GET", _NAMESPACE, namespaceId=finance)  # remembered from here on

    cleanup.delete_role_mappings(finance)

    assert not warm.allowed(BOB, "GET", _NAMESPACE, namespaceId=finance)


def test_what_was_resolved_about_another_namespace_while_settling_is_not_kept_past_it(warm: Warm):  # noqa: F811
    """The last thing resolved while settling took the removed grant from the index: it must not be kept."""
    finance = warm.world.created(ADMIN, "finance", owner=BOB)
    payroll = warm.world.created(ADMIN, "payroll", owner=BOB)
    on_finance = warm.give(CAROL, "data-analyst", finance)
    warm.give(CAROL, "data-analyst", payroll)
    assert warm.allowed(CAROL, "GET", _NAMESPACE, namespaceId=finance)
    warm.hold_the_index()

    warm.take_back(on_finance, finance)

    assert not warm.allowed(CAROL, "GET", _NAMESPACE, namespaceId=finance)
    # A request about payroll: finance's grant comes from the index, which still shows it.
    assert warm.allowed(CAROL, "GET", _NAMESPACE, namespaceId=payroll)
    warm.index_caught_up()
    warm.after_the_settling_time()
    assert not warm.allowed(CAROL, "GET", _NAMESPACE, namespaceId=finance)
