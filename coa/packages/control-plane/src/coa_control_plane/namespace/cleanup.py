# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Shared namespace-teardown cleanup primitives.

Used by the async DELETE handler's error paths and the Step Functions deletion
pipeline (``deletion_pipeline/``). Each function's docstring says whether it
raises or logs and continues.
"""

from __future__ import annotations

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib import request as urllib_request
from urllib.error import HTTPError, URLError

import boto3
import structlog
from botocore.config import Config
from botocore.exceptions import ClientError
from coa_common import async_boto_config
from coa_common.constants import graphrag_index_names
from coa_common.dao import DynamoDBDAO, QueryParams
from coa_common.metadata_store import build_metadata_store_client
from coa_common.opensearch import AossVectorClient

from coa_control_plane.authorization.cache_version import advance_cache_version

logger = structlog.get_logger(__name__)

_MAX_PAGINATION_PAGES = 1000


def delete_athena_workgroup(workgroup_name: str | None) -> None:
    """Delete Athena workgroup. Raises on failure (not-found is OK)."""
    if not workgroup_name:
        return
    athena = boto3.client("athena", region_name=os.environ.get("AWS_REGION", "us-east-1"), config=async_boto_config())
    try:
        athena.delete_work_group(WorkGroup=workgroup_name, RecursiveDeleteOption=True)
        logger.info("athena_workgroup_deleted", workgroup_name=workgroup_name)
    except athena.exceptions.InvalidRequestException as exc:
        if "not found" in str(exc).lower():
            logger.info("athena_workgroup_not_found", workgroup_name=workgroup_name)
        else:
            raise


def delete_metadata_project(namespace_id: str, item: dict[str, Any]) -> None:
    """Delete the namespace's project and everything in it from the metadata store.

    Raises on failure so the pipeline step is retried; the delete is
    idempotent and a project that is already gone is success. No role is
    assumed: access is IAM on the store.
    """
    project_id = item.get("dataZoneProjectId")
    if not project_id:
        logger.info("metadata_store_project_skip", namespace_id=namespace_id, project_id=project_id)
        return
    store = build_metadata_store_client(region_name=os.environ.get("AWS_REGION", "us-east-1"))
    store.delete_project_cascade(project_id=project_id)
    logger.info("metadata_store_project_deleted", namespace_id=namespace_id, project_id=project_id)


def delete_role_mappings(namespace_id: str) -> None:
    """Delete resource-role-mappings for namespace. Raises on failure."""
    if table := os.environ.get("RESOURCE_ROLE_MAPPINGS_TABLE"):
        _delete_all_by_index(table, "NamespaceGrantsIndex", "namespaceKey", f"NS#{namespace_id}")
        # Removed grants stop counting on their principals' next request.
        advance_cache_version(after="namespace grants removed")


def delete_roles(namespace_id: str) -> None:
    """Delete roles for namespace. Raises on failure."""
    if table := os.environ.get("ROLES_TABLE"):
        _delete_all_by_pk(table, f"NS#{namespace_id}")


# Query trace history (docs/cn/interfaces/query-trace-history.md). A namespace's
# records are filed one partition per UTC day: NS#<namespace id>#D#<yyyymmdd>.
# The retention can be configured from 1 to 90 days and may have been longer in
# the past than it is today, so the sweep always covers the longest: 90 days,
# today, and a day either side for the clocks.
QUERY_TRACE_SWEEP_DAYS = 93
# Seconds the sweep may run when the caller gives no deadline.
_QUERY_TRACE_DEFAULT_BUDGET_S = 90.0


def query_trace_partition_keys(namespace_id: str, today: date | None = None) -> list[str]:
    """Partition keys of every day a namespace's query traces can be in, newest first."""
    newest = (today or datetime.now(UTC).date()) + timedelta(days=1)
    return [
        f"NS#{namespace_id}#D#{(newest - timedelta(days=offset)).strftime('%Y%m%d')}"
        for offset in range(QUERY_TRACE_SWEEP_DAYS)
    ]


# The sweep's own client settings. The deadline is checked between calls, so a
# call that hangs after the last check must end by itself well inside the margin
# the step keeps back from the function's timeout (10 s): two seconds to connect,
# three to answer, one attempt. The shared background policy (30 s to answer,
# three attempts) could outlive the function and fail the step.
_QUERY_TRACE_SWEEP_CONFIG = Config(
    connect_timeout=2, read_timeout=3, retries={"mode": "standard", "total_max_attempts": 1}
)

# Partitions emptied at the same time. Each worker reads one day's keys and
# deletes them 25 at a time, so this is also the number of concurrent batch writes.
_QUERY_TRACE_SWEEP_WORKERS = 8
_BATCH_WRITE_MAX_ITEMS = 25


def delete_query_traces(namespace_id: str, *, deadline: float | None = None) -> dict[str, Any]:
    """Delete as many of the namespace's query traces as the time allows. Never raises.

    Best effort, on purpose: these records expire by their own TTL within the
    retention period, and once the namespace is gone they cannot be reached
    through the API (both read actions answer NamespaceNotFound). Failing or
    retrying a namespace deletion for them would add a failure mode to an
    existing operation for something that removes itself. So the sweep deletes
    what it can inside its time box, says in one log event what it did and
    what is left, and returns.

    Does nothing where the deployment keeps no traces (``QUERY_TRACES_TABLE``
    unset, the default).

    Args:
        namespace_id: The namespace being deleted.
        deadline: ``time.monotonic()`` value after which no further page is
            read or written. Default: about 90 seconds from now.

    Returns:
        ``deleted`` (records deleted by this call), ``complete`` (every
        partition was emptied), ``partitionsLeft`` (day partitions not finished)
        and ``remainingEstimate`` (records probably left, None when unknown).
    """
    table_name = os.environ.get("QUERY_TRACES_TABLE")
    if not table_name:
        return {"deleted": 0, "complete": True, "partitionsLeft": 0, "remainingEstimate": 0}
    if deadline is None:
        deadline = time.monotonic() + _QUERY_TRACE_DEFAULT_BUDGET_S
    partitions = query_trace_partition_keys(namespace_id)
    deleted_by_partition: dict[str, int] = {}
    finished: set[str] = set()
    errors: set[str] = set()
    try:
        # The low-level client: one client is safe to share between threads, a
        # resource is not.
        client = boto3.client(
            "dynamodb", region_name=os.environ.get("AWS_REGION", "us-east-1"), config=_QUERY_TRACE_SWEEP_CONFIG
        )

        def sweep(partition: str) -> None:
            try:
                done = _delete_partition(client, table_name, partition, deadline, deleted_by_partition)
            except ClientError as exc:
                errors.add(exc.response.get("Error", {}).get("Code") or type(exc).__name__)
                return
            except Exception as exc:
                errors.add(type(exc).__name__)
                return
            if done:
                finished.add(partition)

        with ThreadPoolExecutor(max_workers=_QUERY_TRACE_SWEEP_WORKERS, thread_name_prefix="trace-sweep") as pool:
            list(pool.map(sweep, partitions))
    except Exception as exc:
        errors.add(type(exc).__name__)

    deleted = sum(deleted_by_partition.values())
    left = len(partitions) - len(finished)
    # A table that does not exist has nothing to delete.
    missing_table = errors == {"ResourceNotFoundException"}
    complete = left == 0 or missing_table
    # Records probably left: the partitions that were finished and held records
    # say how many a day has; unfinished ones are assumed to hold as many.
    busy = [count for partition, count in deleted_by_partition.items() if partition in finished and count]
    estimate: int | None = 0 if complete else (round(sum(busy) / len(busy)) * left if busy else None)
    result = {
        "deleted": deleted,
        "complete": complete,
        "partitionsLeft": 0 if complete else left,
        "remainingEstimate": estimate,
    }
    if complete:
        logger.info("query_traces_deleted", namespace_id=namespace_id, table_missing=missing_table, **result)
    else:
        # Not an error of the deletion: what is left expires by TTL and cannot be
        # read through the API once the namespace is gone.
        logger.warning(
            "query_traces_delete_incomplete",
            namespace_id=namespace_id,
            out_of_time=time.monotonic() >= deadline,
            errors=sorted(errors),
            **result,
        )
    return result


def _delete_partition(
    client: Any, table_name: str, partition: str, deadline: float, deleted_by_partition: dict[str, int]
) -> bool:
    """Delete every record of one day partition. False when the time ran out first."""
    start_key: dict[str, Any] | None = None
    while True:
        if time.monotonic() >= deadline:
            return False
        kwargs: dict[str, Any] = {
            "TableName": table_name,
            "KeyConditionExpression": "pk = :pk",
            "ExpressionAttributeValues": {":pk": {"S": partition}},
            # Keys only: the content of a record is never read here.
            "ProjectionExpression": "pk, sk",
        }
        if start_key:
            kwargs["ExclusiveStartKey"] = start_key
        page = client.query(**kwargs)
        keys = [{"pk": item["pk"], "sk": item["sk"]} for item in page.get("Items", [])]
        for offset in range(0, len(keys), _BATCH_WRITE_MAX_ITEMS):
            pending = [{"DeleteRequest": {"Key": key}} for key in keys[offset : offset + _BATCH_WRITE_MAX_ITEMS]]
            attempt = 0
            while pending:
                if time.monotonic() >= deadline:
                    return False
                response = client.batch_write_item(RequestItems={table_name: pending})
                unprocessed = response.get("UnprocessedItems", {}).get(table_name, [])
                deleted_by_partition[partition] = (
                    deleted_by_partition.get(partition, 0) + len(pending) - len(unprocessed)
                )
                pending = unprocessed
                if pending:
                    # Throttled: give the table a moment, a little longer each time.
                    attempt += 1
                    time.sleep(min(0.05 * 2**attempt, 1.0))
        start_key = page.get("LastEvaluatedKey")
        if not start_key:
            return True


def delete_namespace_records(namespace_id: str, namespace_name: str | None) -> None:
    """Atomically delete namespace record + name reservation via transaction.

    Idempotent: DynamoDB Delete operations in a transaction are no-ops when
    the item doesn't exist (no ConditionExpression is set), so retries from
    Step Functions succeed silently if the records were already removed.
    """
    region = os.environ["AWS_REGION"]
    dynamodb = boto3.client("dynamodb", region_name=region, config=async_boto_config())
    table_name = os.environ["NAMESPACES_TABLE"]

    transact_items = [
        {
            "Delete": {
                "TableName": table_name,
                "Key": {
                    "PK": {"S": f"NS#{namespace_id}"},
                    "SK": {"S": "METADATA"},
                },
            }
        },
    ]

    if namespace_name:
        transact_items.append(
            {
                "Delete": {
                    "TableName": table_name,
                    "Key": {
                        "PK": {"S": f"NS_NAME#{namespace_name}"},
                        "SK": {"S": "RESERVATION"},
                    },
                }
            }
        )

    dynamodb.transact_write_items(TransactItems=transact_items)
    logger.info("namespace_records_deleted", namespace_id=namespace_id, name=namespace_name)


def _delete_all_by_index(table_name: str, index_name: str, pk_attr: str, pk_value: str) -> None:
    """Query all items from a GSI and batch-delete them."""
    region = os.environ["AWS_REGION"]
    dao = DynamoDBDAO(table_name, region=region)
    items = dao.query_all(
        QueryParams(
            key_condition="#pk = :val",
            expression_names={"#pk": pk_attr},
            expression_values={":val": pk_value},
            index_name=index_name,
        ),
        max_pages=_MAX_PAGINATION_PAGES,
    )
    if items:
        keys = [{"PK": item["PK"], "SK": item["SK"]} for item in items]
        dao.batch_delete(keys)


def _delete_all_by_pk(table_name: str, pk_value: str) -> None:
    """Query all items by PK and batch-delete them."""
    region = os.environ["AWS_REGION"]
    dao = DynamoDBDAO(table_name, region=region)
    items = dao.query_all(
        QueryParams(
            key_condition="PK = :pk",
            expression_values={":pk": pk_value},
        ),
        max_pages=_MAX_PAGINATION_PAGES,
    )
    if items:
        keys = [{"PK": item["PK"], "SK": item["SK"]} for item in items]
        dao.batch_delete(keys)


def teardown_vkg_service(namespace_id: str) -> None:
    """Delete a namespace's VKG ECS service, task definitions, log groups and Cloud Map entry.

    Steps:
    1. Delete ECS service (force=True stops running tasks), then confirm it
       is no longer ACTIVE
    2. Deregister the service's task-definition revisions
    3. Delete the service's log group and ``/ecs/vkg-<ns>``, the name without the deployment prefix
    4. Deregister Cloud Map instances + delete Cloud Map service

    Raises on any failure other than "already gone" so the deletion
    pipeline's DeletePlatform step fails retryably instead of orphaning a
    running service. Safe to re-run after a partial or completed teardown.
    Steps 2 and 3 only log their failures: neither leftover keeps anything running.
    Step 3 runs while the service is still DRAINING, so the last lines of tasks
    that are still stopping can be lost with the log groups.
    """
    region = os.environ.get("AWS_REGION", "us-east-1")
    prefix = os.environ.get("RESOURCE_PREFIX", "").rstrip("-")
    cluster_arn = os.environ.get("VKG_CLUSTER_ARN", "")
    cloud_map_ns_id = os.environ.get("CLOUD_MAP_NAMESPACE_ID", "")

    if not cluster_arn:
        logger.warning("vkg_teardown_skipped_no_cluster_arn", namespace_id=namespace_id)
        return

    ecs_client = boto3.client("ecs", region_name=region, config=async_boto_config())
    service_name = f"{prefix}-vkg-{namespace_id}" if prefix else f"vkg-{namespace_id}"
    _delete_vkg_ecs_service(ecs_client, cluster_arn, service_name, namespace_id)
    _deregister_vkg_task_definitions(ecs_client, namespace_id, service_name)
    logs_client = boto3.client("logs", region_name=region, config=async_boto_config())
    for log_group in (f"/ecs/{service_name}", f"/ecs/vkg-{namespace_id}"):
        _delete_vkg_log_group(logs_client, namespace_id, log_group)

    if not cloud_map_ns_id:
        return

    sd_client = boto3.client("servicediscovery", region_name=region, config=async_boto_config())
    _delete_vkg_cloud_map_service(sd_client, cloud_map_ns_id, namespace_id)


def _delete_vkg_ecs_service(ecs_client: Any, cluster_arn: str, service_name: str, namespace_id: str) -> None:
    """Force-delete the ECS service; raise unless it (or its cluster) is gone, DRAINING or INACTIVE afterwards."""
    try:
        response = ecs_client.delete_service(cluster=cluster_arn, service=service_name, force=True)
    except ecs_client.exceptions.ServiceNotFoundException:
        logger.info("vkg_service_not_found", namespace_id=namespace_id, service_name=service_name)
        return
    except ecs_client.exceptions.ClusterNotFoundException:
        # A deleted cluster has no services left to delete.
        logger.info("vkg_cluster_not_found", namespace_id=namespace_id, service_name=service_name)
        return
    except ecs_client.exceptions.ServiceNotActiveException:
        logger.info("vkg_service_not_active", namespace_id=namespace_id, service_name=service_name)
        return

    # The delete's own response carries the new status; a describe straight after
    # can still read the old one.
    status = (response.get("service") or {}).get("status")
    if status == "ACTIVE":
        raise RuntimeError(f"VKG service {service_name} is still ACTIVE after delete_service")
    logger.info("vkg_service_deleted", namespace_id=namespace_id, service_name=service_name, status=status)


def _delete_vkg_cloud_map_service(sd_client: Any, cloud_map_ns_id: str, namespace_id: str) -> None:
    """Deregister instances and delete the Cloud Map service; already-gone counts as done."""
    service_id = _find_cloud_map_service_id(sd_client, cloud_map_ns_id, f"vkg-{namespace_id}")
    if service_id is None:
        logger.info("vkg_cloud_map_not_found", namespace_id=namespace_id)
        return

    inst_paginator = sd_client.get_paginator("list_instances")
    for inst_page in inst_paginator.paginate(ServiceId=service_id):
        for inst in inst_page.get("Instances", []):
            try:
                sd_client.deregister_instance(ServiceId=service_id, InstanceId=inst["Id"])
            except (sd_client.exceptions.InstanceNotFound, sd_client.exceptions.DuplicateRequest):
                # DuplicateRequest: ECS is deregistering the same task after the force-delete.
                continue

    # Retry: ECS may still hold a reference briefly after force-delete
    for attempt in range(4):
        try:
            sd_client.delete_service(Id=service_id)
            break
        except sd_client.exceptions.ServiceNotFound:
            break
        except sd_client.exceptions.ResourceInUse:
            if attempt == 3:
                raise
            time.sleep(2**attempt)
    logger.info("vkg_cloud_map_deleted", namespace_id=namespace_id)


def _find_cloud_map_service_id(sd_client: Any, cloud_map_ns_id: str, service_name: str) -> str | None:
    svc_paginator = sd_client.get_paginator("list_services")
    for page in svc_paginator.paginate(
        Filters=[{"Name": "NAMESPACE_ID", "Values": [cloud_map_ns_id], "Condition": "EQ"}]
    ):
        for svc in page.get("Services", []):
            if svc["Name"] == service_name:
                return svc["Id"]
    return None


def _deregister_vkg_task_definitions(ecs_client: Any, namespace_id: str, family: str) -> None:
    """Deregister every ACTIVE revision the VKG reload Lambda registered for the namespace. Best-effort.

    The family is named like the service. ``familyPrefix`` is a prefix match, so
    the exact family is compared on each ARN.
    """
    arns: list[str] = []
    done = 0
    try:
        arns = [
            arn
            for page in ecs_client.get_paginator("list_task_definitions").paginate(familyPrefix=family, status="ACTIVE")
            for arn in page.get("taskDefinitionArns", [])
            if arn.rpartition("/")[2].rpartition(":")[0] == family
        ]
        for arn in arns:
            ecs_client.deregister_task_definition(taskDefinition=arn)
            done += 1
        logger.info("vkg_task_definitions_deregistered", namespace_id=namespace_id, count=len(arns))
    except Exception as e:
        logger.error(
            "vkg_task_definitions_deregister_failed",
            namespace_id=namespace_id,
            family=family,
            deregistered=done,
            listed=len(arns),
            error_type=type(e).__name__,
        )


def _delete_vkg_log_group(logs_client: Any, namespace_id: str, log_group: str) -> None:
    try:
        logs_client.delete_log_group(logGroupName=log_group)
        logger.info("vkg_log_group_deleted", namespace_id=namespace_id, log_group=log_group)
    except logs_client.exceptions.ResourceNotFoundException:
        logger.info("vkg_log_group_not_found", namespace_id=namespace_id, log_group=log_group)
    except Exception as e:
        logger.error(
            "vkg_log_group_delete_failed",
            namespace_id=namespace_id,
            log_group=log_group,
            error_type=type(e).__name__,
            error=str(e),
        )


def delete_graphrag_indexes(namespace_id: str) -> list[str]:
    """Delete the namespace's GraphRAG doc-KG vector indexes. Returns those removed.

    The ``chunk_*``/``topic_*`` indexes (and ``statement_*``, which nothing writes
    but a namespace may still hold) are namespace-scoped: every doc source in a
    namespace shares one GraphRAG tenant id, so they are dropped here and not on
    source deletion. AOSS caps a collection at 1000 indexes, so leaking them
    eventually fails every embedding write.

    Deleting an absent index is a no-op, so this is safe to retry. Raises on a
    real failure, because the leak is unreclaimable once the namespace record is
    gone.
    """
    endpoint = os.environ.get("OSS_ENDPOINT", "")
    if not endpoint:
        logger.warning("oss_endpoint_not_configured", namespace_id=namespace_id)
        return []

    region = os.environ.get("AWS_REGION", "us-east-1")
    # dimensions is irrelevant for a delete but required by the client ctor.
    client = AossVectorClient(endpoint=endpoint, region=region, dimensions=1024, timeout=60)

    removed: list[str] = []
    for index in graphrag_index_names(namespace_id):
        if client.delete_index(index):
            removed.append(index)

    logger.info(
        "graphrag_indexes_deleted",
        namespace_id=namespace_id,
        removed=removed,
        checked=graphrag_index_names(namespace_id),
    )
    return removed


def delete_all_ontologies(namespace_id: str) -> None:
    """Call the ontology-engine to delete all ontology data for a namespace.

    Drops Neptune named graphs, deletes the AOSS vector index, and purges
    all ontology DynamoDB records (registry, jobs, proposals).

    NOT best-effort: raises on failure. The AOSS index is capped at 1000 per
    collection and cannot be targeted once the namespace record is gone, so
    raising lets the pipeline retry or land in DELETE_FAILED instead of leaking.
    """
    endpoint = os.environ.get("ONTOLOGY_ENGINE_ENDPOINT", "").rstrip("/")
    if not endpoint:
        logger.warning("ontology_engine_endpoint_not_configured", namespace_id=namespace_id)
        return

    url = f"{endpoint}/ontologies/?namespace={namespace_id}"
    req = urllib_request.Request(url, method="DELETE")

    try:
        with urllib_request.urlopen(req, timeout=120) as resp:  # noqa: S310
            body = json.loads(resp.read().decode("utf-8"))
            logger.info(
                "all_ontologies_deleted",
                namespace_id=namespace_id,
                graphs_dropped=body.get("graphsDropped"),
                index_deleted=body.get("indexDeleted"),
                dynamo_items_deleted=body.get("dynamoItemsDeleted"),
            )
    except (HTTPError, URLError, OSError) as e:
        logger.error(
            "ontology_deletion_failed",
            namespace_id=namespace_id,
            error=str(e),
        )
        raise


def delete_ontology_artifacts(namespace_id: str) -> None:
    """Delete all S3 ontology artifacts for a namespace. Best-effort.

    Removes everything under ontologies/{namespaceId}/ including induced
    ontologies, latest VKG files, and schema.sql.
    """
    bucket = os.environ.get("ONTOLOGY_BUCKET", "")
    if not bucket:
        return

    region = os.environ.get("AWS_REGION", "us-east-1")
    s3 = boto3.client("s3", region_name=region, config=async_boto_config())
    prefix = f"ontologies/{namespace_id}/"

    try:
        paginator = s3.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
            objects = page.get("Contents", [])
            if not objects:
                continue
            delete_keys = [{"Key": obj["Key"]} for obj in objects]
            s3.delete_objects(Bucket=bucket, Delete={"Objects": delete_keys})
        logger.info("ontology_artifacts_deleted", namespace_id=namespace_id, prefix=prefix)
    except Exception as e:
        logger.error(
            "ontology_artifacts_delete_failed",
            namespace_id=namespace_id,
            error_type=type(e).__name__,
        )
