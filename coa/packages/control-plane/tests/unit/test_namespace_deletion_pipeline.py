# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Unit tests for the namespace deletion Step Functions pipeline Lambda tasks."""

from __future__ import annotations

import json
import threading
import time
from contextlib import ExitStack
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import boto3
import pytest
import structlog
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError
from moto import mock_aws

RESOURCE_PREFIX = "coa"  # the bare prefix these tests name things with; no code under test defaults to it

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def env_vars(monkeypatch):
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("SOURCES_API_FN_NAME", f"{RESOURCE_PREFIX}-dev-sources-api")
    monkeypatch.setenv("METRIC_API_FN_NAME", f"{RESOURCE_PREFIX}-dev-metric-api")
    monkeypatch.setenv("NAMESPACES_TABLE", "test-namespaces")


@pytest.fixture(autouse=True)
def reset_singletons():
    yield
    import coa_control_plane.namespace.deletion_pipeline.delete_metrics as dm
    import coa_control_plane.namespace.deletion_pipeline.delete_platform as dp
    import coa_control_plane.namespace.deletion_pipeline.delete_sources as ds
    import coa_control_plane.namespace.deletion_pipeline.mark_failed as mf

    ds._lambda_client = None
    dm._lambda_client = None
    mf._ns_dao = None
    dp._ns_dao = None


def _lambda_payload(status_code: int, body: dict) -> dict:
    return {
        "Payload": MagicMock(read=lambda: json.dumps({"statusCode": status_code, "body": json.dumps(body)}).encode())
    }


class TestDeleteSources:
    def test_deletes_all_sources_across_pages(self):
        from coa_control_plane.namespace.deletion_pipeline import delete_sources

        mock_client = MagicMock()
        mock_client.invoke.side_effect = [
            _lambda_payload(200, {"items": [{"sourceId": "src-1"}], "nextToken": "page2"}),
            _lambda_payload(200, {"sourceId": "src-1"}),
            _lambda_payload(200, {"items": [{"sourceId": "src-2"}]}),
            _lambda_payload(200, {"sourceId": "src-2"}),
        ]

        with patch.object(delete_sources, "_get_lambda_client", return_value=mock_client):
            result = delete_sources.handler({"namespaceId": "ns-123"}, None)

        assert result["sourcesDeleted"] == 2
        assert mock_client.invoke.call_count == 4

    def test_no_sources_returns_zero(self):
        from coa_control_plane.namespace.deletion_pipeline import delete_sources

        mock_client = MagicMock()
        mock_client.invoke.return_value = _lambda_payload(200, {"items": []})

        with patch.object(delete_sources, "_get_lambda_client", return_value=mock_client):
            result = delete_sources.handler({"namespaceId": "ns-123"}, None)

        assert result["sourcesDeleted"] == 0

    def test_delete_404_is_treated_as_success(self):
        """A source deleted by a concurrent request (race) must not fail the step."""
        from coa_control_plane.namespace.deletion_pipeline import delete_sources

        mock_client = MagicMock()
        mock_client.invoke.side_effect = [
            _lambda_payload(200, {"items": [{"sourceId": "src-1"}]}),
            _lambda_payload(404, {"error": "not found"}),
        ]

        with patch.object(delete_sources, "_get_lambda_client", return_value=mock_client):
            result = delete_sources.handler({"namespaceId": "ns-123"}, None)

        assert result["sourcesDeleted"] == 1

    def test_delete_failure_raises(self):
        from coa_control_plane.namespace.deletion_pipeline import delete_sources

        mock_client = MagicMock()
        mock_client.invoke.side_effect = [
            _lambda_payload(200, {"items": [{"sourceId": "src-1"}]}),
            _lambda_payload(500, {"error": "boom"}),
        ]

        with patch.object(delete_sources, "_get_lambda_client", return_value=mock_client), pytest.raises(RuntimeError):
            delete_sources.handler({"namespaceId": "ns-123"}, None)

    def test_lambda_function_error_raises(self):
        from coa_control_plane.namespace.deletion_pipeline import delete_sources

        mock_client = MagicMock()
        mock_client.invoke.return_value = {
            "Payload": MagicMock(read=lambda: json.dumps({"errorMessage": "boom"}).encode()),
            "FunctionError": "Unhandled",
        }

        with patch.object(delete_sources, "_get_lambda_client", return_value=mock_client), pytest.raises(RuntimeError):
            delete_sources.handler({"namespaceId": "ns-123"}, None)


class TestDeleteMetrics:
    def test_bulk_deletes_all_with_delete_all_flag(self):
        """Uses deleteAll: true for authoritative namespace-scoped deletion."""
        from coa_control_plane.namespace.deletion_pipeline import delete_metrics

        mock_client = MagicMock()
        mock_client.invoke.return_value = _lambda_payload(200, {"deleted": 5})

        with patch.object(delete_metrics, "_get_lambda_client", return_value=mock_client):
            result = delete_metrics.handler({"namespaceId": "ns-123"}, None)

        assert result == {"metricsDeleted": 5}
        assert mock_client.invoke.call_count == 1  # single bulk-delete call, no list

        delete_event = json.loads(mock_client.invoke.call_args.kwargs["Payload"])
        assert delete_event["resource"] == "/namespaces/{namespaceId}/bulk-delete-metrics"
        body = json.loads(delete_event["body"])
        assert body == {"deleteAll": True}

    def test_returns_zero_when_no_metrics_deleted(self):
        """Idempotent: works even when namespace has no metrics."""
        from coa_control_plane.namespace.deletion_pipeline import delete_metrics

        mock_client = MagicMock()
        mock_client.invoke.return_value = _lambda_payload(200, {"deleted": 0})

        with patch.object(delete_metrics, "_get_lambda_client", return_value=mock_client):
            result = delete_metrics.handler({"namespaceId": "empty-ns"}, None)

        assert result == {"metricsDeleted": 0}

    def test_delete_failure_raises(self):
        from coa_control_plane.namespace.deletion_pipeline import delete_metrics

        mock_client = MagicMock()
        mock_client.invoke.return_value = _lambda_payload(500, {"error": "boom"})

        with patch.object(delete_metrics, "_get_lambda_client", return_value=mock_client), pytest.raises(RuntimeError):
            delete_metrics.handler({"namespaceId": "ns-123"}, None)


class TestDeleteOntology:
    def test_calls_both_cleanup_functions(self):
        from coa_control_plane.namespace.deletion_pipeline import delete_ontology

        with (
            patch.object(delete_ontology, "delete_all_ontologies") as mock_ont,
            patch.object(delete_ontology, "delete_ontology_artifacts") as mock_s3,
        ):
            result = delete_ontology.handler({"namespaceId": "ns-123"}, None)

        mock_ont.assert_called_once_with("ns-123")
        mock_s3.assert_called_once_with("ns-123")
        assert result == {"namespaceId": "ns-123"}


_PLATFORM_CALLS = (
    "teardown_vkg_service",
    "delete_athena_workgroup",
    "delete_metadata_project",
    "delete_role_mappings",
    "delete_roles",
    "delete_query_traces",
)


class TestDeletePlatform:
    @pytest.fixture(autouse=True)
    def ns_record(self):
        from coa_control_plane.namespace.deletion_pipeline import delete_platform

        dao = MagicMock()
        dao.get.return_value = {
            "PK": "NS#ns-123",
            "SK": "METADATA",
            "status": "DELETING",
            "athenaWorkgroupName": "wg-1",
            "dataZoneProjectId": "proj-1",
        }
        with patch.object(delete_platform, "_get_ns_dao", return_value=dao):
            yield dao

    def _run(self, event):
        from coa_control_plane.namespace.deletion_pipeline import delete_platform

        with ExitStack() as stack:
            mocks = {name: stack.enter_context(patch.object(delete_platform, name)) for name in _PLATFORM_CALLS}
            try:
                return delete_platform.handler(event, None), mocks
            except Exception as exc:  # noqa: BLE001 - surfaced to the test with the mocks
                return exc, mocks

    @pytest.mark.parametrize("status", ["ACTIVE", "ARCHIVED", "DELETED", "DELETE_FAILED"])
    def test_a_namespace_not_deleting_is_left_alone(self, ns_record, status):
        ns_record.get.return_value = {**ns_record.get.return_value, "status": status}

        result, mocks = self._run({"namespaceId": "ns-123"})

        assert isinstance(result, RuntimeError)
        for mock in mocks.values():
            mock.assert_not_called()

    def test_a_missing_namespace_is_already_finalized(self, ns_record):
        ns_record.get.return_value = None

        result, mocks = self._run({"namespaceId": "ns-123"})

        assert result == {"namespaceId": "ns-123"}
        for mock in mocks.values():
            mock.assert_not_called()

    def test_resource_ids_come_from_the_record_not_the_input(self, ns_record):
        result, mocks = self._run(
            {"namespaceId": "ns-123", "athenaWorkgroupName": "other-wg", "dataZoneProjectId": "x"}
        )

        assert result == {"namespaceId": "ns-123"}
        mocks["delete_athena_workgroup"].assert_called_once_with("wg-1")
        mocks["delete_metadata_project"].assert_called_once_with("ns-123", {"dataZoneProjectId": "proj-1"})
        ns_record.get.assert_called_once_with({"PK": "NS#ns-123", "SK": "METADATA"}, consistent_read=True)

    def test_calls_all_platform_cleanup_steps(self):
        from coa_control_plane.namespace.deletion_pipeline import delete_platform

        with (
            patch.object(delete_platform, "teardown_vkg_service") as mock_vkg,
            patch.object(delete_platform, "delete_athena_workgroup") as mock_athena,
            patch.object(delete_platform, "delete_metadata_project") as mock_smu,
            patch.object(delete_platform, "delete_role_mappings") as mock_rrm,
            patch.object(delete_platform, "delete_roles") as mock_roles,
        ):
            result = delete_platform.handler(
                {"namespaceId": "ns-123", "athenaWorkgroupName": "wg-1", "dataZoneProjectId": "proj-1"}, None
            )

        mock_vkg.assert_called_once_with("ns-123")
        mock_athena.assert_called_once_with("wg-1")
        mock_smu.assert_called_once_with("ns-123", {"dataZoneProjectId": "proj-1"})
        mock_rrm.assert_called_once_with("ns-123")
        mock_roles.assert_called_once_with("ns-123")
        assert result == {"namespaceId": "ns-123"}

    def test_query_traces_are_deleted_last_within_the_functions_remaining_time(self):
        from coa_control_plane.namespace.deletion_pipeline import delete_platform

        order: list[str] = []
        context = SimpleNamespace(get_remaining_time_in_millis=lambda: 100_000)
        with ExitStack() as stack:
            mocks = {
                name: stack.enter_context(
                    patch.object(delete_platform, name, side_effect=lambda *a, _n=name, **k: order.append(_n))
                )
                for name in _PLATFORM_CALLS
            }
            before = time.monotonic()
            result = delete_platform.handler({"namespaceId": "ns-123"}, context)

        assert result == {"namespaceId": "ns-123"}
        assert order[-1] == "delete_query_traces"
        assert order.index("delete_roles") < order.index("delete_query_traces")
        (args, kwargs) = mocks["delete_query_traces"].call_args
        assert args == ("ns-123",)
        # 100 s remaining less the 10 s margin.
        assert 89.0 <= kwargs["deadline"] - before <= 91.0

    def test_the_trace_cleanup_never_fails_the_step(self):
        """The records expire by TTL: nothing about them may leave a namespace in DELETE_FAILED."""
        from coa_control_plane.namespace.deletion_pipeline import delete_platform

        for outcome in (
            {"side_effect": RuntimeError("boom")},
            {"side_effect": ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "Query")},
            {"return_value": {"deleted": 5, "complete": False, "partitionsLeft": 90, "remainingEstimate": None}},
        ):
            with ExitStack() as stack:
                for name in _PLATFORM_CALLS:
                    stack.enter_context(patch.object(delete_platform, name))
                delete_platform.delete_query_traces.configure_mock(**outcome)
                assert delete_platform.handler({"namespaceId": "ns-123"}, None) == {"namespaceId": "ns-123"}
                delete_platform.delete_roles.assert_called_once_with("ns-123")

    def test_without_a_lambda_context_the_sweep_takes_its_default_budget(self):
        from coa_control_plane.namespace.deletion_pipeline import delete_platform

        assert delete_platform._sweep_deadline(None) is None
        assert delete_platform._sweep_deadline(SimpleNamespace(get_remaining_time_in_millis=lambda: "x")) is None
        short = SimpleNamespace(get_remaining_time_in_millis=lambda: 3_000)
        assert delete_platform._sweep_deadline(short) <= time.monotonic()


TRACES_TABLE = "coa-test-query-traces"


def _trace_table():
    return boto3.resource("dynamodb", region_name="us-east-1").create_table(
        TableName=TRACES_TABLE,
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
        AttributeDefinitions=[
            {"AttributeName": "pk", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
            {"AttributeName": "requestId", "AttributeType": "S"},
        ],
        GlobalSecondaryIndexes=[
            {
                "IndexName": "requestId-index",
                "KeySchema": [{"AttributeName": "requestId", "KeyType": "HASH"}],
                "Projection": {"ProjectionType": "KEYS_ONLY"},
            }
        ],
        BillingMode="PAY_PER_REQUEST",
    )


def _put_traces(table, namespace_id: str, days_ago: int, count: int) -> None:
    day = datetime.now(UTC) - timedelta(days=days_ago)
    with table.batch_writer() as batch:
        for index in range(count):
            ts = day.strftime("%Y-%m-%dT%H:%M:%S.") + f"{index:03d}Z"
            request_id = f"{namespace_id}-{days_ago}-{index}"
            batch.put_item(
                Item={
                    "pk": f"NS#{namespace_id}#D#{day.strftime('%Y%m%d')}",
                    "sk": f"{ts}#{request_id}",
                    "requestId": request_id,
                    "namespaceId": namespace_id,
                    "question": "what was asked",
                }
            )


def _remaining(table) -> list[str]:
    items, kwargs = [], {}
    while True:
        page = table.scan(**kwargs)
        items.extend(page["Items"])
        if "LastEvaluatedKey" not in page:
            return sorted(item["requestId"] for item in items)
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


class TestDeleteQueryTraces:
    """The namespace's query traces go with the namespace, as far as the time allows."""

    @pytest.fixture
    def table(self, monkeypatch):
        monkeypatch.setenv("QUERY_TRACES_TABLE", TRACES_TABLE)
        monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
        monkeypatch.delenv("AWS_PROFILE", raising=False)
        with mock_aws():
            yield _trace_table()

    def test_off_by_default_nothing_is_touched(self, monkeypatch):
        from coa_control_plane.namespace import cleanup

        monkeypatch.delenv("QUERY_TRACES_TABLE", raising=False)
        with patch.object(cleanup, "boto3") as boto:
            result = cleanup.delete_query_traces("ns-123")
        assert result == {"deleted": 0, "complete": True, "partitionsLeft": 0, "remainingEstimate": 0}
        boto.resource.assert_not_called()
        boto.client.assert_not_called()

    def test_every_partition_of_the_namespace_is_emptied_and_no_other(self, table):
        from coa_control_plane.namespace import cleanup

        for days_ago, count in ((0, 30), (1, 3), (29, 2), (60, 4), (90, 1)):
            _put_traces(table, "ns-123", days_ago, count)
        _put_traces(table, "ns-other", 0, 5)
        _put_traces(table, "ns-1234", 0, 2)  # an id that merely starts the same

        with structlog.testing.capture_logs() as logs:
            result = cleanup.delete_query_traces("ns-123")

        assert result == {"deleted": 40, "complete": True, "partitionsLeft": 0, "remainingEstimate": 0}
        assert _remaining(table) == sorted([f"ns-other-0-{i}" for i in range(5)] + [f"ns-1234-0-{i}" for i in range(2)])
        # The index follows the table.
        assert (
            table.query(
                IndexName="requestId-index",
                KeyConditionExpression=Key("requestId").eq("ns-123-0-0"),
            )["Count"]
            == 0
        )
        (event,) = [entry for entry in logs if entry["event"].startswith("query_traces_")]
        assert (event["event"], event["deleted"], event["complete"], event["namespace_id"]) == (
            "query_traces_deleted",
            40,
            True,
            "ns-123",
        )

    def test_a_second_run_finds_nothing(self, table):
        from coa_control_plane.namespace import cleanup

        _put_traces(table, "ns-123", 0, 3)
        assert cleanup.delete_query_traces("ns-123")["deleted"] == 3
        assert cleanup.delete_query_traces("ns-123") == {
            "deleted": 0,
            "complete": True,
            "partitionsLeft": 0,
            "remainingEstimate": 0,
        }

    def test_more_than_one_page_and_more_than_one_batch_of_a_partition(self, table):
        from coa_control_plane.namespace import cleanup

        _put_traces(table, "ns-123", 0, 130)
        real = boto3.client("dynamodb", region_name="us-east-1")
        queries: list[dict] = []
        batches: list[int] = []

        class _Paged:
            """The real client, answering 60 keys a page."""

            def query(self, **kwargs):
                queries.append(kwargs)
                return real.query(Limit=60, **kwargs)

            def batch_write_item(self, RequestItems):  # noqa: N803  (the boto3 keyword)
                (requests,) = RequestItems.values()
                batches.append(len(requests))
                return real.batch_write_item(RequestItems=RequestItems)

        with patch.object(cleanup.boto3, "client", return_value=_Paged()):
            assert cleanup.delete_query_traces("ns-123")["deleted"] == 130
        assert _remaining(table) == []
        assert sum(1 for q in queries if "ExclusiveStartKey" in q) >= 2
        assert all(q["ProjectionExpression"] == "pk, sk" for q in queries)
        assert max(batches) == 25 and sum(batches) == 130

    def test_partitions_are_swept_in_parallel(self, table):
        """Eight day partitions at a time, each a query and its batch writes."""
        from coa_control_plane.namespace import cleanup

        for days_ago in range(20):
            _put_traces(table, "ns-123", days_ago, 2)
        real = boto3.client("dynamodb", region_name="us-east-1")
        lock = threading.Lock()
        state = {"now": 0, "peak": 0}

        class _Slow:
            def query(self, **kwargs):
                with lock:
                    state["now"] += 1
                    state["peak"] = max(state["peak"], state["now"])
                time.sleep(0.02)
                try:
                    with lock:  # moto is not safe to call from several threads at once
                        return real.query(**kwargs)
                finally:
                    with lock:
                        state["now"] -= 1

            def batch_write_item(self, **kwargs):
                with lock:
                    return real.batch_write_item(**kwargs)

        with patch.object(cleanup.boto3, "client", return_value=_Slow()):
            result = cleanup.delete_query_traces("ns-123")
        assert (result["deleted"], result["complete"]) == (40, True)
        assert _remaining(table) == []
        assert 2 <= state["peak"] <= cleanup._QUERY_TRACE_SWEEP_WORKERS == 8

    def test_unprocessed_items_are_sent_again(self, table):
        from coa_control_plane.namespace import cleanup

        _put_traces(table, "ns-123", 0, 10)
        real = boto3.client("dynamodb", region_name="us-east-1")
        throttled = {"left": 1}

        class _Throttling:
            query = staticmethod(real.query)

            def batch_write_item(self, RequestItems):  # noqa: N803
                ((name, requests),) = RequestItems.items()
                if throttled["left"] and len(requests) > 3:
                    throttled["left"] -= 1
                    real.batch_write_item(RequestItems={name: requests[:-3]})
                    return {"UnprocessedItems": {name: requests[-3:]}}
                return real.batch_write_item(RequestItems=RequestItems)

        with patch.object(cleanup.boto3, "client", return_value=_Throttling()), patch.object(cleanup.time, "sleep"):
            result = cleanup.delete_query_traces("ns-123")
        assert (result["deleted"], result["complete"]) == (10, True)
        assert _remaining(table) == []

    def test_the_time_is_checked_between_repeated_batch_writes(self, table):
        """A table that keeps answering "unprocessed" must not hold the sweep past its deadline."""
        from coa_control_plane.namespace import cleanup

        _put_traces(table, "ns-123", 0, 5)
        real = boto3.client("dynamodb", region_name="us-east-1")
        writes = {"n": 0}

        class _NeverProcesses:
            query = staticmethod(real.query)

            def batch_write_item(self, RequestItems):  # noqa: N803
                writes["n"] += 1
                return {"UnprocessedItems": RequestItems}

        # The clock passes the deadline after the third write of the one batch.
        clock = lambda: 100.0 if writes["n"] >= 3 else 0.0  # noqa: E731
        with (
            patch.object(cleanup.boto3, "client", return_value=_NeverProcesses()),
            patch.object(cleanup.time, "monotonic", side_effect=clock),
            patch.object(cleanup.time, "sleep"),
        ):
            result = cleanup.delete_query_traces("ns-123", deadline=50.0)

        assert writes["n"] == 3  # not a fourth: the deadline is looked at before each one
        assert (result["deleted"], result["complete"]) == (0, False)
        assert len(_remaining(table)) == 5

    def test_the_sweeps_client_gives_up_on_a_hung_call_inside_the_steps_margin(self, table):
        """A call that hangs after the last deadline check must end before the function does."""
        from coa_control_plane.namespace import cleanup
        from coa_control_plane.namespace.deletion_pipeline import delete_platform

        built: list[dict] = []
        real_client = boto3.client

        def spy(service, **kwargs):
            built.append({"service": service, **kwargs})
            return real_client(service, **kwargs)

        with patch.object(cleanup.boto3, "client", side_effect=spy):
            cleanup.delete_query_traces("ns-123")
        (call,) = built
        config = call["config"]
        assert call["service"] == "dynamodb"
        assert (config.connect_timeout, config.read_timeout) == (2, 3)
        assert config.retries == {"mode": "standard", "total_max_attempts": 1}
        # One call at its worst (connect + read) and one backoff fit in the margin kept from the timeout.
        assert config.connect_timeout + config.read_timeout + 1.0 < delete_platform._EXIT_MARGIN_S
        # Not the shared background policy (30 s to answer, three attempts).
        assert cleanup.async_boto_config().read_timeout > config.read_timeout

    def test_the_sweep_covers_the_longest_retention_and_the_clock_margins(self):
        from coa_control_plane.namespace import cleanup

        keys = cleanup.query_trace_partition_keys("ns-123", today=date(2026, 11, 30))
        assert len(keys) == len(set(keys)) == 93
        assert keys[0] == "NS#ns-123#D#20261201"  # tomorrow, for a clock ahead of this one
        assert "NS#ns-123#D#20261130" in keys
        assert "NS#ns-123#D#20260901" in keys  # 90 days before today
        assert keys[-1] == "NS#ns-123#D#20260831"

    def test_running_out_of_time_is_logged_and_is_not_an_error(self, table):
        """A namespace with more records than the time box holds must still be deleted."""
        from coa_control_plane.namespace import cleanup

        for days_ago in range(12):
            _put_traces(table, "ns-123", days_ago, 4)
        real = boto3.client("dynamodb", region_name="us-east-1")
        lock = threading.Lock()
        calls = {"n": 0}

        class _Counting:
            def query(self, **kwargs):
                with lock:
                    calls["n"] += 1
                    return real.query(**kwargs)

            def batch_write_item(self, **kwargs):
                with lock:
                    return real.batch_write_item(**kwargs)

        # The clock passes the deadline once 40 partitions have been asked about.
        clock = lambda: 100.0 if calls["n"] >= 40 else 0.0  # noqa: E731
        with (
            patch.object(cleanup.boto3, "client", return_value=_Counting()),
            patch.object(cleanup.time, "monotonic", side_effect=clock),
            structlog.testing.capture_logs() as logs,
        ):
            result = cleanup.delete_query_traces("ns-123", deadline=50.0)

        assert result["complete"] is False
        assert 0 < result["partitionsLeft"] < 93
        assert result["deleted"] + len(_remaining(table)) == 48
        (event,) = [entry for entry in logs if entry["event"].startswith("query_traces_")]
        assert event["event"] == "query_traces_delete_incomplete"
        assert event["log_level"] == "warning"
        assert (event["out_of_time"], event["errors"]) == (True, [])
        assert (event["deleted"], event["partitionsLeft"]) == (result["deleted"], result["partitionsLeft"])
        assert "remainingEstimate" in event
        # A later run (a retry of the step, or nothing at all: TTL) finishes it.
        assert cleanup.delete_query_traces("ns-123")["complete"] is True
        assert _remaining(table) == []

    def test_the_estimate_of_what_is_left_comes_from_the_partitions_that_were_finished(self, monkeypatch):
        from coa_control_plane.namespace import cleanup

        monkeypatch.setenv("QUERY_TRACES_TABLE", TRACES_TABLE)

        def fake(client, table_name, partition, deadline, deleted):
            day = int(partition[-2:])
            if day % 2:  # every other day is finished, with 100 records each
                deleted[partition] = 100
                return True
            deleted[partition] = 7  # started, not finished
            return False

        with patch.object(cleanup, "_delete_partition", side_effect=fake), patch.object(cleanup.boto3, "client"):
            result = cleanup.delete_query_traces("ns-123", deadline=time.monotonic() + 60)
        assert result["complete"] is False
        assert result["remainingEstimate"] == 100 * result["partitionsLeft"]

        with (
            patch.object(cleanup, "_delete_partition", return_value=False),
            patch.object(cleanup.boto3, "client"),
        ):
            assert cleanup.delete_query_traces("ns-123", deadline=time.monotonic() + 60)["remainingEstimate"] is None

    def test_a_missing_table_has_nothing_to_delete(self, monkeypatch):
        from coa_control_plane.namespace import cleanup

        monkeypatch.setenv("QUERY_TRACES_TABLE", "no-such-table")
        monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
        with mock_aws(), structlog.testing.capture_logs() as logs:
            result = cleanup.delete_query_traces("ns-123")
        assert result == {"deleted": 0, "complete": True, "partitionsLeft": 0, "remainingEstimate": 0}
        (event,) = [entry for entry in logs if entry["event"].startswith("query_traces_")]
        assert (event["event"], event["table_missing"]) == ("query_traces_deleted", True)

    @pytest.mark.parametrize(
        "failure",
        [
            ClientError({"Error": {"Code": "AccessDeniedException", "Message": "arn:secret-detail"}}, "Query"),
            ClientError({"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "x"}}, "Query"),
            RuntimeError("boom"),
        ],
    )
    def test_any_failure_is_logged_by_its_type_and_does_not_raise(self, table, failure):
        from coa_control_plane.namespace import cleanup

        failing = SimpleNamespace(query=MagicMock(side_effect=failure))
        with patch.object(cleanup.boto3, "client", return_value=failing), structlog.testing.capture_logs() as logs:
            result = cleanup.delete_query_traces("ns-123")
        assert result == {"deleted": 0, "complete": False, "partitionsLeft": 93, "remainingEstimate": None}
        (event,) = [entry for entry in logs if entry["event"].startswith("query_traces_")]
        assert event["event"] == "query_traces_delete_incomplete"
        assert event["errors"] == [
            failure.response["Error"]["Code"] if isinstance(failure, ClientError) else "RuntimeError"
        ]
        assert "secret-detail" not in json.dumps(logs, default=str)

    def test_a_client_that_cannot_be_built_does_not_raise(self, table):
        from coa_control_plane.namespace import cleanup

        with patch.object(cleanup.boto3, "client", side_effect=RuntimeError("no region")):
            assert cleanup.delete_query_traces("ns-123")["complete"] is False
