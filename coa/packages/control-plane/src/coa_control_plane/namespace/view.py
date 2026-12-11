# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The ``namespace`` object a namespace read or update answers with, from the namespaces-table item."""

from __future__ import annotations

from typing import Any

from coa_common.language_tags import effective_namespace_language

from .source_count import source_count_of


def namespace_view(item: dict[str, Any], **derived: Any) -> dict[str, Any]:
    """The stored fields of ``item``, then ``derived``; a field that is ``None`` is left out."""
    view = {
        "namespaceId": item.get("namespaceId"),
        "name": item.get("name"),
        "displayName": item.get("displayName"),
        "description": item.get("description"),
        "owner": item.get("owner"),
        "status": item.get("status"),
        "language": effective_namespace_language(item),
        "dataZoneProjectId": item.get("dataZoneProjectId"),
        "sourceCount": source_count_of(item),
        "createdAt": item.get("createdAt"),
        "updatedAt": item.get("updatedAt"),
        "athenaWorkgroupName": item.get("athenaWorkgroupName"),
        **derived,
    }
    return {key: value for key, value in view.items() if value is not None}
