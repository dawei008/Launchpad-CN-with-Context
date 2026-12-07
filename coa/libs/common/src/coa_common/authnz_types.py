# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Canonical ResourceRoleMapping schema — single source of truth."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel


class PrincipalType(StrEnum):
    """Kind of principal a role grant is issued to."""

    USER = "User"
    AGENT = "Agent"
    GROUP = "Group"


class ResourceType(StrEnum):
    """Kind of resource a role grant applies to."""

    NAMESPACE = "Namespace"
    DATA_SOURCE = "DataSource"
    TABLE = "Table"
    METRIC = "Metric"
    DOC_SOURCE = "DocSource"
    PLATFORM = "Platform"


# The seeded ``default`` role row is not an assignable role and must not appear
# in the platform-role surface.
NON_ASSIGNABLE_ROLE_IDS: frozenset[str] = frozenset({"default"})

PLATFORM_ADMIN_ROLE = "platform-admin"

# The platform roles whose built-in contract spans every namespace. Code that
# widens what a principal sees or passes because of a platform role names these,
# never "holds any GLOBAL role": a GLOBAL grant of another role (the namespace
# creator's, a stale or mis-seeded row) opens no namespace.
CROSS_NAMESPACE_ROLE_IDS: frozenset[str] = frozenset({PLATFORM_ADMIN_ROLE, "platform-viewer"})

# The platform role that permits creating a namespace and nothing else
# (coa_authorization/seed/global_namespace_creator.cedar). Its holder becomes the
# owner of what they create; a grant of it may carry ``maxNamespaces``, how many
# namespaces the holder may have created at one time.
NAMESPACE_CREATOR_ROLE = "namespace-creator"
DEFAULT_MAX_CREATED_NAMESPACES = 5
MAX_CREATED_NAMESPACES_BOUND = 100


class ResourceRoleMapping(BaseModel):
    """DynamoDB record for ResourceRoleMappings table.

    PK: `<resourceType>::<resourceId>#<principalType>::<principalId>`
    SK: `ROLE#<roleId>`

    GSI PrincipalIndex:        PK=principalKey, SK=resourceRoleKey
    GSI NamespaceGrantsIndex:  PK=namespaceKey, SK=principalRoleKey
    """

    # Keys
    PK: str
    SK: str

    # Core grant fields
    resourceType: ResourceType
    resourceId: str
    principalType: PrincipalType
    principalId: str
    role: str

    # GSI attributes
    principalKey: str
    resourceRoleKey: str
    namespaceKey: str
    principalRoleKey: str

    # Provenance
    grantedBy: str
    grantedAt: str

    # Optional overrides
    tableAllowlist: list[str] | None = None
    columnDenylist: dict[str, list[str]] | None = None
    rowFilters: dict[str, str] | None = None
    allowedMetrics: list[str] | None = None
    cedarPolicy: str | None = None
