# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Get Namespace handler."""

from __future__ import annotations

import os
from typing import Any

from coa_common.constants import datasource_external_id, validate_namespace_id
from coa_common.dao import DynamoDBDAO
from coa_common.response import api_response

from coa_control_plane.namespace.view import namespace_view
from coa_control_plane.namespace.vkg_health import resolve_vkg_health_with_reason

_ns_dao: DynamoDBDAO | None = None


def _get_ns_dao() -> DynamoDBDAO:
    global _ns_dao
    if _ns_dao is None:
        _ns_dao = DynamoDBDAO(os.environ["NAMESPACES_TABLE"], region=os.environ["AWS_REGION"])
    return _ns_dao


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Handle GET /namespaces/{namespaceId}."""
    path_params = event.get("pathParameters") or {}
    namespace_id = path_params.get("namespaceId", "")

    if not namespace_id:
        return api_response(400, {"message": "namespaceId is required"})
    try:
        validate_namespace_id(namespace_id)
    except ValueError as exc:
        return api_response(400, {"message": str(exc)})

    item = _get_ns_dao().get({"PK": f"NS#{namespace_id}", "SK": "METADATA"})
    if not item:
        return api_response(404, {"message": "Namespace not found"})

    vkg_health, vkg_health_reason = resolve_vkg_health_with_reason(namespace_id)
    response = {
        "namespace": namespace_view(
            item,
            # Derived, not stored: the ExternalId a customer must pin in the trust
            # policy of any cross-account role they onboard into this namespace.
            datasourceExternalId=datasource_external_id(namespace_id),
            vkgHealth=vkg_health,
            vkgHealthReason=vkg_health_reason,
        )
    }

    return api_response(200, response)
