# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The sources API on the DynamoDB metadata store (DynamoDB, on moto).

Every test goes through the API's own construction point
(``database_routes._get_metadata_store``), so it proves both that the point uses
the factory and that the route logic works on the store: the table list with
its page token, the invalid-token 400 through the route's real
``_is_search_validation_error``, single-table lookup, and source deletion.

Classes are reached through the modules under test (``type(client)``) rather
than imported here: ``test_sources_handler.py``
re-imports ``coa_common`` in a fixture, after which a class imported at
collection time is no longer the one the handlers use.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import pytest
from coa_common.domain_models import Column, Table
from coa_common.metadata_store.testing import DEFAULT_METADATA_TABLE, mock_metadata_store_table
from coa_common.table_forms import build_forms_input

os.environ.setdefault("SOURCES_TABLE", "test-sources")
os.environ.setdefault("SOURCE_SCAN_JOBS_TABLE", "test-scan-jobs")
os.environ.setdefault("NAMESPACES_TABLE", "test-namespaces")
os.environ.setdefault("SCAN_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123/scan-queue")

# Import sources_handler FIRST to resolve the circular import, then database_routes.
import coa_sources.api.sources_handler as _sh  # noqa: E402, I001
import coa_sources.api.database_routes as _dr  # noqa: E402, I001
from tests.unit.conftest import dao_double  # noqa: E402

pytestmark = pytest.mark.unit

_DR = "coa_sources.api.database_routes"
_NAMESPACE_ID = "5f0e84a0-e29b-41d4-a716-4466554400ab"
_SOURCE_ID = "src-db-001"
_OTHER_SOURCE_ID = "src-db-002"


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    monkeypatch.setenv("METADATA_STORE_TABLE_NAME", DEFAULT_METADATA_TABLE)
    with (
        mock_metadata_store_table() as tbl,
        patch(f"{_DR}._BUCKET_NAME", ""),
    ):
        yield tbl


@pytest.fixture
def store(table: Any) -> Any:  # noqa: ARG001
    """The client the API builds for itself."""
    return _dr._get_metadata_store()


@pytest.fixture
def project(store: Any) -> Iterator[str]:
    project_id = store.create_project(name=_NAMESPACE_ID).project_id
    ns_dao = dao_double()
    ns_dao.get.return_value = {"dataZoneProjectId": project_id}
    with patch(f"{_DR}._get_ns_dao", return_value=ns_dao):
        yield project_id


def _seed(store: Any, project_id: str, source_id: str, names: list[str], columns: int = 2) -> None:
    for name in names:
        table = Table(
            name=name,
            database="sales",
            data_source_id=f"DS#{source_id}",
            columns=[Column(name=f"c{i}", data_type="string") for i in range(columns)],
        )
        store.create_asset(
            project_id=project_id,
            name=f"DS#{source_id}:{table.table_id}",
            type_identifier="CoaRelationalTable",
            description=f"Table: {name}",
            forms_input=build_forms_input(table),
        )


def _source_names(store: Any, project_id: str, source_id: str) -> list[str]:
    names: list[str] = []
    token: str | None = None
    while True:
        page = store.search_assets(project_id=project_id, search_text=f"DS#{source_id}:", next_token=token)
        names += [item.name for item in page.items]
        token = page.next_token
        if not token:
            return names


def _list(qs: dict[str, str] | None = None, source_id: str = _SOURCE_ID) -> tuple[int, dict[str, Any]]:
    result = _dr._handle_list_tables({"httpMethod": "GET", "queryStringParameters": qs or {}}, _NAMESPACE_ID, source_id)
    return result["statusCode"], json.loads(result["body"])


class TestConstructionPoint:
    def test_sources_api_builds_the_dynamodb_store(self, store):
        assert type(store).__name__ == "DynamoDBMetadataStore"


class TestListTablesRoute:
    def test_pages_through_the_route_with_the_token_it_returned(self, project, store):
        _seed(store, project, _SOURCE_ID, [f"t{i}" for i in range(5)], columns=3)
        _seed(store, project, _OTHER_SOURCE_ID, ["other"])

        seen: list[str] = []
        qs: dict[str, str] = {"maxResults": "2"}
        pages = 0
        while True:
            status, body = _list(qs)
            assert status == 200
            assert len(body["items"]) <= 2
            assert all(item["columnCount"] == 3 for item in body["items"])
            seen += [item["tableId"] for item in body["items"]]
            pages += 1
            if "nextToken" not in body:
                break
            qs = {"maxResults": "2", "nextToken": body["nextToken"]}

        assert seen == [f"sales.t{i}" for i in range(5)]
        assert pages == 3

    @pytest.mark.parametrize(
        "token",
        ["garbage", "eyJvZmZzZXQiOjI1fQ==", "eyJQSyI6ICJhIiwgIlNLIjogImIifQ", "dzfake:50"],
    )
    def test_invalid_next_token_is_http_400(self, project, store, token):
        """The store's refusal must be recognised by the route's own ``_is_search_validation_error``."""
        _seed(store, project, _SOURCE_ID, ["orders"])

        status, body = _list({"nextToken": token})

        assert status == 400
        assert body == {"error": "Invalid nextToken"}

    def test_token_of_another_source_is_http_400(self, project, store):
        _seed(store, project, _OTHER_SOURCE_ID, ["a", "b"])
        _seed(store, project, _SOURCE_ID, ["a", "b"])
        _, other = _list({"maxResults": "1"}, source_id=_OTHER_SOURCE_ID)

        status, body = _list({"nextToken": other["nextToken"]})

        assert status == 400
        assert body == {"error": "Invalid nextToken"}

    def test_store_outage_stays_http_500(self, project, store):
        with patch.object(type(store), "search_assets", side_effect=RuntimeError("down")):
            status, body = _list({"nextToken": "anything"})
        assert status == 500
        assert body == {"error": "Failed to search tables"}

    def test_forms_come_inline_without_a_per_asset_fallback(self, project, store):
        _seed(store, project, _SOURCE_ID, ["orders", "customers"])
        with patch.object(type(store), "get_asset_forms", side_effect=AssertionError("no fallback")):
            status, body = _list()
        assert status == 200
        assert len(body["items"]) == 2
        assert "skippedAssets" not in body


class TestTableTooLargeToStore:
    """An edit that makes a table's metadata exceed the store's item limit is a clear 4xx, not a 500."""

    def _edit(self, description: str) -> tuple[int, dict[str, Any]]:
        event = {"body": json.dumps({"overrides": {"description": description}})}
        with patch(f"{_DR}._assert_source_reviewable", return_value=None):
            result = _dr._handle_update_table_metadata(event, _NAMESPACE_ID, _SOURCE_ID, "sales.orders")
        return result["statusCode"], json.loads(result["body"])

    def test_oversized_edit_is_http_413_naming_the_table_and_the_size(self, project, store):
        import base64

        _seed(store, project, _SOURCE_ID, ["orders"])
        # About 800 KB that does not compress below the 350,000-byte limit.
        status, body = self._edit(base64.b64encode(os.urandom(600_000)).decode())

        assert status == 413
        assert "Table 'sales.orders' metadata is too large to store" in body["error"]
        assert "(limit 350000 bytes)" in body["error"]
        assert "bytes after compression" in body["error"]
        assert "was not saved" in body["error"]

    def test_refused_edit_leaves_the_stored_table_unchanged(self, project, store):
        import base64

        _seed(store, project, _SOURCE_ID, ["orders"])
        asset = store.find_asset_by_name(project_id=project, name=f"DS#{_SOURCE_ID}:sales.orders")
        before = store.get_asset_forms(asset_id=asset.asset_id)

        status, _ = self._edit(base64.b64encode(os.urandom(600_000)).decode())

        assert status == 413
        assert store.get_asset_forms(asset_id=asset.asset_id) == before

    def test_an_edit_that_fits_is_saved(self, project, store):
        _seed(store, project, _SOURCE_ID, ["orders"])
        # 200,000 characters of prose: above the inline threshold once in the form, far below the limit compressed.
        status, body = self._edit("Customer orders, one row per order line. " * 5000)
        assert status == 200
        assert body["tableId"] == "sales.orders"

    def test_other_write_failures_stay_http_500(self, project, store):
        _seed(store, project, _SOURCE_ID, ["orders"])
        with patch.object(type(store), "create_asset_revision", side_effect=RuntimeError("down")):
            status, body = self._edit("new description")
        assert status == 500
        assert body == {"error": "Failed to write metadata update"}


class TestFindTableAsset:
    def test_finds_the_exact_table_right_after_it_was_written(self, project, store):
        _seed(store, project, _SOURCE_ID, ["orders", "order_items", "orders_archive"])

        asset = _dr._find_table_asset(_dr._get_metadata_store(), project, _SOURCE_ID, "sales.orders")

        assert asset is not None
        assert asset.name == f"DS#{_SOURCE_ID}:sales.orders"

    def test_missing_table_is_none(self, project, store):
        _seed(store, project, _SOURCE_ID, ["orders_archive"])
        assert _dr._find_table_asset(_dr._get_metadata_store(), project, _SOURCE_ID, "sales.orders") is None


class TestSourceDeletion:
    def test_removes_every_asset_of_the_source_and_only_those(self, project, store):
        _seed(store, project, _SOURCE_ID, [f"t{i:03d}" for i in range(130)])
        _seed(store, project, _OTHER_SOURCE_ID, ["keep"])

        removed, complete = _sh._delete_source_datazone_assets(_NAMESPACE_ID, _SOURCE_ID)

        assert (removed, complete) == (130, True)
        assert _source_names(store, project, _SOURCE_ID) == []
        assert _source_names(store, project, _OTHER_SOURCE_ID) == [f"DS#{_OTHER_SOURCE_ID}:sales.keep"]

    def test_repeating_the_deletion_is_complete_with_nothing_to_do(self, project, store):
        _seed(store, project, _SOURCE_ID, ["a"])
        assert _sh._delete_source_datazone_assets(_NAMESPACE_ID, _SOURCE_ID) == (1, True)
        assert _sh._delete_source_datazone_assets(_NAMESPACE_ID, _SOURCE_ID) == (0, True)
