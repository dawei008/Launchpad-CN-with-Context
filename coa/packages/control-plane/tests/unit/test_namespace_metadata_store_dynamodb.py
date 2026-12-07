# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Namespace create and teardown on the real metadata store (DynamoDB, on moto)."""

from __future__ import annotations

import os
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock, patch

import boto3
import pytest
from coa_common.dao import PaginatedResult
from coa_common.metadata_store import DynamoDBMetadataStore, MetadataStoreError
from coa_common.metadata_store.testing import DEFAULT_METADATA_TABLE, mock_metadata_store_table

os.environ.update(
    {
        "NAMESPACES_TABLE": "test-namespaces",
        "ROLES_TABLE": "test-roles",
        "RESOURCE_ROLE_MAPPINGS_TABLE": "test-role-mappings",
        "AWS_REGION": "us-east-1",
        "AWS_DEFAULT_REGION": "us-east-1",
    }
)

from coa_control_plane.namespace import cleanup, create_handler  # noqa: E402
from coa_control_plane.namespace.creation import Caller  # noqa: E402
from coa_control_plane.namespace.deletion_pipeline import delete_platform  # noqa: E402
from coa_control_plane.namespace.service import NamespaceService  # noqa: E402
from coa_control_plane_server.models.create_namespace_request_content import (  # noqa: E402
    CreateNamespaceRequestContent,
)

pytestmark = pytest.mark.unit

_ADMIN = Caller(principal="admin@co.com", groups=(), platform_admin=True)

_FORMS = [{"formName": "CoaTableMetadata", "typeIdentifier": "CoaTableMetadata", "content": "{}"}]
_ROLE_TEMPLATES = [
    {
        "PK": "ROLE_TEMPLATE",
        "SK": "ROLE#admin",
        "roleName": "admin",
        "scope": "NAMESPACE",
        "cedarPolicy": "permit(...);",
    }
]


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    monkeypatch.setenv("METADATA_STORE_TABLE_NAME", DEFAULT_METADATA_TABLE)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    with mock_metadata_store_table() as tbl:
        yield tbl


@pytest.fixture
def store(table: Any) -> DynamoDBMetadataStore:  # noqa: ARG001
    return DynamoDBMetadataStore(table_name=DEFAULT_METADATA_TABLE, region_name="us-east-1")


def _populated_project(store: DynamoDBMetadataStore, assets: int = 30) -> str:
    project_id = store.create_project(name="5f0e84a0-e29b-41d4-a716-4466554400ab").project_id
    for i in range(assets):
        store.create_asset(
            project_id=project_id,
            name=f"DS#src-1:db.t{i:02d}",
            type_identifier="CoaRelationalTable",
            forms_input=_FORMS,
        )
    return project_id


_real_boto3_client = boto3.client


def _no_datazone_or_sts(service: str, **kwargs: Any) -> Any:
    """``boto3.client`` that refuses the services a deployment without DataZone must not call."""
    if service in ("datazone", "sts", "ssm"):
        raise AssertionError(f"unexpected boto3 client for {service!r}")
    return _real_boto3_client(service, **kwargs)


class TestDeleteMetadataProject:
    def test_removes_the_project_and_everything_in_it(self, store, table, monkeypatch):
        project_id = _populated_project(store)
        # The teardown needs no DataZone client and no assumed role.
        monkeypatch.setattr(cleanup.boto3, "client", _no_datazone_or_sts)

        cleanup.delete_metadata_project("ns-123", {"dataZoneProjectId": project_id})

        assert table.scan(ConsistentRead=True)["Items"] == []

    def test_leaves_other_namespaces_alone(self, store, table):
        doomed = _populated_project(store, assets=5)
        kept = _populated_project(store, assets=5)

        cleanup.delete_metadata_project("ns-123", {"dataZoneProjectId": doomed})

        items = table.scan(ConsistentRead=True)["Items"]
        assert len(items) == 1 + 5 * 2
        assert {i["projectId"] for i in items} == {kept}

    def test_retry_after_success_is_success(self, store):
        """Step Functions retries DeletePlatform; the second run finds nothing."""
        project_id = _populated_project(store, assets=2)
        cleanup.delete_metadata_project("ns-123", {"dataZoneProjectId": project_id})
        cleanup.delete_metadata_project("ns-123", {"dataZoneProjectId": project_id})

    @pytest.mark.parametrize("item", [{}, {"dataZoneProjectId": None}, {"dataZoneProjectId": ""}])
    def test_namespace_without_a_project_is_skipped(self, table, item):
        with patch.object(DynamoDBMetadataStore, "delete_project_cascade") as cascade:
            cleanup.delete_metadata_project("ns-123", item)
        cascade.assert_not_called()

    def test_failure_is_raised_so_the_step_is_retried(self, store):
        project_id = _populated_project(store, assets=1)
        with (
            patch.object(DynamoDBMetadataStore, "delete_project_cascade", side_effect=MetadataStoreError("throttled")),
            pytest.raises(MetadataStoreError, match="throttled"),
        ):
            cleanup.delete_metadata_project("ns-123", {"dataZoneProjectId": project_id})


class TestDeletePlatformStep:
    def test_pipeline_step_empties_the_metadata_store(self, store, table):
        """The Step Functions task, with its other teardown calls stubbed out."""
        project_id = _populated_project(store, assets=12)
        ns_dao = MagicMock()
        ns_dao.get.return_value = {"status": "DELETING", "dataZoneProjectId": project_id, "athenaWorkgroupName": None}

        with (
            patch.object(delete_platform, "_get_ns_dao", return_value=ns_dao),
            patch.object(delete_platform, "teardown_vkg_service"),
            patch.object(delete_platform, "delete_athena_workgroup"),
            patch.object(delete_platform, "delete_role_mappings"),
            patch.object(delete_platform, "delete_roles"),
        ):
            result = delete_platform.handler({"namespaceId": "ns-123"}, None)

        assert result == {"namespaceId": "ns-123"}
        assert table.scan(ConsistentRead=True)["Items"] == []


class TestNamespaceCreate:
    def _service(self, store: DynamoDBMetadataStore) -> NamespaceService:
        ns_dao = MagicMock(spec=["query", "put", "delete", "update", "_table_name"])
        ns_dao._table_name = "test-namespaces"
        ns_dao.query.return_value = PaginatedResult(items=[])
        roles_dao = MagicMock(spec=["query", "put", "_table_name"])
        roles_dao._table_name = "test-roles"
        roles_dao.query.return_value = PaginatedResult(items=_ROLE_TEMPLATES)
        mappings_dao = MagicMock(spec=["put", "_table_name"])
        mappings_dao._table_name = "test-role-mappings"
        return NamespaceService(
            namespaces_dao=ns_dao, roles_dao=roles_dao, mappings_dao=mappings_dao, metadata_store=store
        )

    def test_create_makes_a_project_without_role_membership_or_ssm(self, store, table):
        """There is no project-access role to look up: the store authorizes by IAM."""
        svc = self._service(store)
        with (
            patch("coa_control_plane.namespace.service.boto3.client", side_effect=_no_datazone_or_sts),
            patch.object(svc, "_create_athena_workgroup", return_value="wg"),
        ):
            detail = svc.create(CreateNamespaceRequestContent(name="sales", owner="alice@co.com"), created_by=_ADMIN)

        items = table.scan(ConsistentRead=True)["Items"]
        assert [i["entity"] for i in items] == ["PROJECT"]
        assert items[0]["projectId"] == detail.data_zone_project_id
        assert items[0]["name"] == detail.namespace_id
        # The id written to the namespace row is the one teardown later deletes by.
        written = [c.args[0] for c in svc._ns_dao.put.call_args_list if "dataZoneProjectId" in c.args[0]]
        assert written[0]["dataZoneProjectId"] == detail.data_zone_project_id

    def test_handler_builds_the_dynamodb_store(self, table, monkeypatch):  # noqa: ARG002
        monkeypatch.setattr(create_handler, "_service", None)
        with patch.object(create_handler, "DynamoDBDAO"):
            service = create_handler._get_service()
        assert isinstance(service._metadata_store, DynamoDBMetadataStore)
        monkeypatch.setattr(create_handler, "_service", None)
