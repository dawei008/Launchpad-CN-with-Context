# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Deletion pipeline step: platform-level cleanup.

Tears down the VKG ECS service, Athena workgroup, metadata store project, and
namespace role mappings/roles. Each raises on failure (already-deleted is
not a failure), so the state machine's retry policy applies and, once
retries are exhausted, the namespace lands in DELETE_FAILED: Finalize
deletes the namespace record, so a VKG service left running here would be
orphaned with nothing left to retry its delete.

Where the deployment keeps query traces (``QUERY_TRACES_TABLE``), the
namespace's traces are deleted last, in the time the function has left. That
part is best effort and never fails the step: what is left expires by TTL.
"""

from __future__ import annotations

import os
import time
from typing import Any

import structlog
from coa_common.dao import DynamoDBDAO
from coa_control_plane_server.models.namespace_status import NamespaceStatus

from coa_control_plane.namespace.cleanup import (
    delete_athena_workgroup,
    delete_metadata_project,
    delete_query_traces,
    delete_role_mappings,
    delete_roles,
    teardown_vkg_service,
)

logger = structlog.get_logger(__name__)

_ns_dao: DynamoDBDAO | None = None


def _get_ns_dao() -> DynamoDBDAO:
    global _ns_dao  # noqa: PLW0603
    if _ns_dao is None:
        _ns_dao = DynamoDBDAO(os.environ["NAMESPACES_TABLE"], region=os.environ["AWS_REGION"])
    return _ns_dao


# Seconds of the function's remaining time kept back from the trace sweep, so
# that running out of time is reported by the step, not by a killed function.
_EXIT_MARGIN_S = 10.0


def _sweep_deadline(context: Any) -> float | None:
    """When the query-trace sweep must stop: the function's remaining time less a margin."""
    remaining_ms = getattr(context, "get_remaining_time_in_millis", None)
    if not callable(remaining_ms):
        return None
    try:
        return time.monotonic() + max(0.0, float(remaining_ms()) / 1000 - _EXIT_MARGIN_S)
    except (TypeError, ValueError):
        return None


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Step Functions task: platform-level namespace cleanup.

    Input: {"namespaceId": str}. The workgroup and metadata store project ids come
    from the namespace record, which must be DELETING; ids in the input are ignored.
    Output: {"namespaceId": str}
    """
    namespace_id = event["namespaceId"]
    record = _get_ns_dao().get({"PK": f"NS#{namespace_id}", "SK": "METADATA"}, consistent_read=True)
    if record is None:
        logger.info("namespace_platform_cleanup_skipped_no_record", namespace_id=namespace_id)
        return {"namespaceId": namespace_id}
    if record.get("status") != NamespaceStatus.DELETING:
        # The delete API starts the execution just before it writes DELETING; the step's retry covers that window.
        raise RuntimeError(f"namespace {namespace_id} is {record.get('status')}, not DELETING")

    teardown_vkg_service(namespace_id)
    delete_athena_workgroup(record.get("athenaWorkgroupName"))
    delete_metadata_project(namespace_id, {"dataZoneProjectId": record.get("dataZoneProjectId")})

    delete_role_mappings(namespace_id)
    delete_roles(namespace_id)

    # Last, and best effort: it deletes what it can in the time the function has
    # left and never fails the step. What it leaves expires by TTL and is out of
    # the API's reach once the namespace is gone.
    try:
        delete_query_traces(namespace_id, deadline=_sweep_deadline(context))
    except Exception:
        logger.warning("query_traces_delete_failed", namespace_id=namespace_id, exc_info=True)

    logger.info("namespace_platform_cleanup_complete", namespace_id=namespace_id)
    return {"namespaceId": namespace_id}
