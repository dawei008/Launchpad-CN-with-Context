# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Why the query history is not filtered by the table and column restrictions of the one who reads it.

Decided, not overlooked (``docs/cn/interfaces/query-trace-history.md`` §6): the
records of other people are read only by someone permitted ``manageNamespace``,
and with the seed policies those are exactly the principals permitted
``grantPermissions`` on the namespace. They decide every grant of the namespace,
the one that carries a restriction on themselves included, so a restriction on
their own grant is not a boundary the history could hold against them. Everyone
else reads only their own records: answers they were given.

This file pins the premise. A role that may read the whole history without being
able to change the grants makes the decision wrong, and must fail here first.
"""

from __future__ import annotations

import pytest
from coa_serve.query_trace_actions import record_view
from coa_serve.schema_visibility import SchemaVisibility
from coa_serve.tier2.cedar_authorizer import RealCedarAuthorizer

pytestmark = pytest.mark.unit

NS = "demo"
NAMESPACE_ROLES = (
    "namespace-owner",
    "namespace-maintainer",
    "data-steward",
    "data-analyst",
    "ontology-analyst",
    "mcp-service-reader",
)
GLOBAL_ROLES = ("platform-admin", "platform-viewer")


def _profiles() -> dict[str, dict]:
    profiles = {role: {"userId": "u", "resourceRoles": [{"role": role, "resourceUID": NS}]} for role in NAMESPACE_ROLES}
    profiles.update({role: {"userId": "u", "globalRoles": [role]} for role in GLOBAL_ROLES})
    return profiles


def _permitted(action: str) -> set[str]:
    authorizer = RealCedarAuthorizer(fail_open_no_roles=False)
    return {
        role
        for role, profile in _profiles().items()
        if authorizer._evaluate_action(
            action=action, namespace=NS, profile=profile, deny_reason="", allow_no_roles_bypass=False
        ).allowed
    }


def test_whoever_reads_the_whole_history_also_decides_the_grants():
    readers = {
        role
        for role, profile in _profiles().items()
        if RealCedarAuthorizer(fail_open_no_roles=False).can_manage_namespace(namespace=NS, profile=profile)
    }

    assert readers == {"platform-admin", "namespace-owner", "namespace-maintainer"}
    assert readers == _permitted("manageNamespace")
    assert readers <= _permitted("grantPermissions")


def test_a_restriction_on_the_readers_own_grant_does_not_change_what_a_record_shows():
    """The record is shown by the viewer's schema rights alone: there is no table or column filter to pass."""
    record = {
        "requestId": "r-1",
        "namespaceId": NS,
        "question": "which tiers are there?",
        "answerPreview": "gold, silver, vip",
        "sql": "SELECT DISTINCT tier FROM customers",
        "steps": "[]",
    }

    view, withheld = record_view(record, SchemaVisibility(source=True, ontology=True))

    assert view["answerPreview"] == "gold, silver, vip"
    assert view["sql"] == "SELECT DISTINCT tier FROM customers"
    assert withheld == []
