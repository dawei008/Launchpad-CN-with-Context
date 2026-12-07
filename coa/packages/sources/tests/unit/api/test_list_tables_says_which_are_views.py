# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The table listing of a source says which of its tables are views.

A caller with a column restriction reads a registered view only when the grant
has an entry for the view. Whoever writes such a grant has to know which
registered relations are views: the listing says so (``isView``), from the kind
the scan stored and the list the SQL firewall reads (``VIEW_FORMATS``), so that
what is listed as a view is what the firewall treats as one.
"""

from __future__ import annotations

import json
import os
from unittest.mock import MagicMock, patch

import pytest
from coa_common.constants import VIEW_FORMATS
from coa_common.domain_models import BusinessMetadata, ReviewStatus, Table, TechnicalMetadata
from coa_common.table_forms import build_forms_input

# The module reads its tables at import: the same stand-in names as the other route tests.
os.environ.setdefault("SOURCES_TABLE", "test-sources")
os.environ.setdefault("SOURCE_SCAN_JOBS_TABLE", "test-scan-jobs")
os.environ.setdefault("NAMESPACES_TABLE", "test-namespaces")
os.environ.setdefault("SCAN_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123/scan-queue")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

import coa_sources.api.sources_handler  # noqa: F401, E402, I001
import coa_sources.api.database_routes as _dr  # noqa: E402, I001
from tests.unit.conftest import dao_double  # noqa: E402

pytestmark = pytest.mark.unit

_DR = "coa_sources.api.database_routes"
_NAMESPACE_ID = "550e8400-e29b-41d4-a716-446655440000"
_SOURCE_ID = "src-db-001"


def _asset(name: str, fmt: str, status: ReviewStatus = ReviewStatus.APPROVED) -> MagicMock:
    """One asset, with the form a scan writes for a relation of kind ``fmt``."""
    table = Table(
        name=name,
        database="sales",
        data_source_id=_SOURCE_ID,
        technical_metadata=TechnicalMetadata(format=fmt),
        business_metadata=BusinessMetadata(review_status=status),
    )
    asset = MagicMock()
    asset.name = f"DS#{_SOURCE_ID}:sales.{name}"
    asset.asset_id = f"asset-{name}"
    asset.forms_output = [
        {"formName": form["formName"], "content": form["content"]} for form in build_forms_input(table)
    ]
    return asset


def _listed(*assets: MagicMock, qs: dict | None = None) -> list[dict]:
    namespaces = dao_double()
    namespaces.get.return_value = {"dataZoneProjectId": "proj-123"}
    found = MagicMock()
    found.items = list(assets)
    found.next_token = None
    store = MagicMock()
    store.search_assets.return_value = found
    event = {"httpMethod": "GET", "queryStringParameters": qs or {}}
    with (
        patch(f"{_DR}._get_ns_dao", return_value=namespaces),
        patch(f"{_DR}._get_metadata_store", return_value=store),
    ):
        response = _dr._handle_list_tables(event, _NAMESPACE_ID, _SOURCE_ID)
    assert response["statusCode"] == 200
    return json.loads(response["body"])["items"]


@pytest.mark.parametrize("fmt", sorted(VIEW_FORMATS))
def test_a_relation_the_scan_recorded_as_a_view_is_listed_as_one(fmt):
    (item,) = _listed(_asset("customers_v", fmt))

    assert item["isView"] is True


@pytest.mark.parametrize("fmt", ["view", " View ", "virtual_view", "materialized view"])
def test_the_kind_is_read_as_the_firewall_reads_it(fmt):
    """Without case and outer blanks (``relation_catalog._approved``)."""
    (item,) = _listed(_asset("customers_v", fmt))

    assert item["isView"] is True


@pytest.mark.parametrize("fmt", ["parquet", "iceberg", "EXTERNAL_TABLE", "", "TABLE", "VIEWS", "MY_VIEW"])
def test_a_table_is_not(fmt):
    (item,) = _listed(_asset("customers", fmt))

    assert "isView" not in item


def test_each_row_says_it_for_itself():
    items = _listed(_asset("customers", "parquet"), _asset("customers_v", "VIRTUAL_VIEW"), _asset("orders", ""))

    assert {item["name"]: item.get("isView", False) for item in items} == {
        "customers": False,
        "customers_v": True,
        "orders": False,
    }


def test_the_review_status_filter_still_applies_to_views():
    """What a restricted caller can be let into is an APPROVED view: the filter finds exactly those."""
    items = _listed(
        _asset("customers_v", "VIEW"),
        _asset("pending_v", "VIEW", ReviewStatus.PENDING_REVIEW),
        qs={"reviewStatus": "APPROVED"},
    )

    assert [(item["name"], item["isView"]) for item in items] == [("customers_v", True)]
