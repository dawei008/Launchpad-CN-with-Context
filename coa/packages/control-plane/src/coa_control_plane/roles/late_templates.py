# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Built-in namespace roles whose template may be newer than a namespace.

A namespace gets its roles when it is created: the templates under
``NAMESPACE_TEMPLATE`` are copied to ``NS#<namespace>``, and both the role
listing and grant creation read that copy. A template seeded later is therefore
missing from every namespace older than it, where a grant of it would be refused
with "Role not found in namespace".

The roles named in ``OFFERED_IN_EVERY_NAMESPACE`` are read from the template when
a namespace has no copy of its own, so an older namespace offers them without a
migration. Nothing is written: a namespace's own copy, when it has one, wins.

Only roles listed here are treated this way. ``mcp-service-reader`` is one of them:
which namespaces a service runtime serves is set after the deployment (the pin in the
identity's control item), so the namespace whose owner is to grant the role may be any
namespace, also one older than the template. Its template exists only in a deployment
with a service identity; without one the role is offered nowhere. Offering
the role opens nothing: a grant of it is for the namespace's owner to decide, and the
service runtime serves the namespace only while an operator has pinned it as well.
"""

from __future__ import annotations

from typing import Any

from coa_common.dao import DynamoDBDAO

ROLE_SK_PREFIX = "ROLE#"
TEMPLATE_PK = "NAMESPACE_TEMPLATE"

# Role ids whose template stands in for a missing namespace copy.
OFFERED_IN_EVERY_NAMESPACE: frozenset[str] = frozenset({"ontology-analyst", "mcp-service-reader"})

# A role every namespace has had since it was created (its owner's grant names it).
_ANCHOR_ROLE = "namespace-owner"


def namespace_role(roles_dao: DynamoDBDAO, namespace_id: str, role_id: str) -> dict[str, Any] | None:
    """The role ``role_id`` as namespace ``namespace_id`` offers it, or None.

    The namespace's own item when it has one; otherwise, for a role in
    ``OFFERED_IN_EVERY_NAMESPACE``, the template shaped like a namespace copy.
    """
    item = roles_dao.get({"PK": f"NS#{namespace_id}", "SK": f"{ROLE_SK_PREFIX}{role_id}"})
    if item or role_id not in OFFERED_IN_EVERY_NAMESPACE:
        return item or None
    # The lookup of the namespace's own copy is also what refuses a grant in a namespace
    # that does not exist. Keep that: stand in only where the namespace has its roles.
    if not roles_dao.get({"PK": f"NS#{namespace_id}", "SK": f"{ROLE_SK_PREFIX}{_ANCHOR_ROLE}"}):
        return None
    return _as_namespace_copy(roles_dao.get({"PK": TEMPLATE_PK, "SK": f"{ROLE_SK_PREFIX}{role_id}"}), namespace_id)


def with_late_templates(roles_dao: DynamoDBDAO, namespace_id: str, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``items`` (the namespace's own role items) plus the late templates it lacks, ordered by role id.

    A namespace with no role items at all is left empty: it does not exist, or
    was never set up, and offering a role there would suggest otherwise.
    """
    if not items:
        return items
    held = {str(item.get("SK", "")).removeprefix(ROLE_SK_PREFIX) for item in items}
    added = [
        copy
        for role_id in sorted(OFFERED_IN_EVERY_NAMESPACE - held)
        if (
            copy := _as_namespace_copy(
                roles_dao.get({"PK": TEMPLATE_PK, "SK": f"{ROLE_SK_PREFIX}{role_id}"}), namespace_id
            )
        )
        is not None
    ]
    if not added:
        return items
    return sorted([*items, *added], key=lambda item: str(item.get("SK", "")))


def _as_namespace_copy(template: dict[str, Any] | None, namespace_id: str) -> dict[str, Any] | None:
    """A template item in the shape namespace creation gives its copies."""
    if not template:
        return None
    copy = {
        "PK": f"NS#{namespace_id}",
        "SK": template["SK"],
        "name": template.get("name", ""),
        "description": template.get("description", ""),
        "isBuiltIn": True,
        "scope": template.get("scope", "NAMESPACE"),
        "cedarPolicy": template.get("cedarPolicy"),
    }
    return {key: value for key, value in copy.items() if value is not None}
