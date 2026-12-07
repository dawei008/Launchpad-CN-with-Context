# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Unit tests for list_datasources in induce_catalog — new sources table schema and filtering."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

RESOURCE_PREFIX = "coa"  # the bare prefix these tests name things with; no code under test defaults to it


def _make_request(table_items: list[dict]) -> tuple[MagicMock, MagicMock]:
    """Build a mock FastAPI request with a DynamoDB table returning the given items."""
    mock_table = MagicMock()
    mock_table.scan.return_value = {"Items": table_items}

    mock_resource = MagicMock()
    mock_resource.Table.return_value = mock_table

    request = MagicMock()
    request.app.state.config = {
        "smus_datasources_table": f"{RESOURCE_PREFIX}-dev-sources",
        "smus_region": "us-east-1",
    }
    return request, mock_resource


@pytest.mark.unit
class TestListDatasourcesFiltering:
    """Tests that list_datasources correctly filters to DATABASE sources only."""

    def test_includes_glue_database_source(self):
        from coa_ontology.induce_catalog import list_datasources

        request, mock_resource = _make_request(
            [
                {
                    "PK": "NS#ns1",
                    "SK": "SRC#abc",
                    "name": "my-db",
                    "status": "APPROVED",
                    "sourceType": "DATABASE",
                    "sourceSubType": "GLUE_DATABASE",
                    "tablesDiscovered": 5,
                    "tablesApproved": 3,
                    "namespaceId": "ns1",
                },
            ]
        )

        with patch("boto3.resource", return_value=mock_resource):
            result = list_datasources(request, "ns1")

        assert len(result) == 1
        assert result[0]["datasourceId"] == "abc"
        assert result[0]["sourceType"] == "DATABASE"

    def test_excludes_rdf_sparql_graph_source(self):
        """A graph source has no tables to induce from; its classes are imported."""
        from coa_ontology.induce_catalog import list_datasources

        request, mock_resource = _make_request(
            [
                {
                    "PK": "NS#ns1",
                    "SK": "SRC#graph1",
                    "name": "support-graph",
                    "status": "APPROVED",
                    "sourceType": "DATABASE",
                    "sourceSubType": "RDF_SPARQL",
                    "namespaceId": "ns1",
                },
            ]
        )

        with patch("boto3.resource", return_value=mock_resource):
            result = list_datasources(request, "ns1")

        assert result == []

    def test_includes_jdbc_database_source(self):
        from coa_ontology.induce_catalog import list_datasources

        request, mock_resource = _make_request(
            [
                {
                    "PK": "NS#ns1",
                    "SK": "SRC#jdbc1",
                    "name": "jdbc-db",
                    "status": "APPROVED",
                    "sourceType": "DATABASE",
                    "sourceSubType": "JDBC_DATABASE",
                    "tablesDiscovered": 10,
                    "tablesApproved": 10,
                    "namespaceId": "ns1",
                },
            ]
        )

        with patch("boto3.resource", return_value=mock_resource):
            result = list_datasources(request, "ns1")

        assert len(result) == 1
        assert result[0]["datasourceId"] == "jdbc1"

    def test_excludes_an_unknown_database_sub_type(self):
        """An unrecognised DATABASE sub-type is dropped rather than induced on a guess."""
        from coa_ontology.induce_catalog import list_datasources

        request, mock_resource = _make_request(
            [
                {
                    "PK": "NS#ns1",
                    "SK": "SRC#future1",
                    "name": "not-yet-supported",
                    "status": "APPROVED",
                    "sourceType": "DATABASE",
                    "sourceSubType": "SOME_FUTURE_WAREHOUSE",
                    "tablesDiscovered": 1,
                    "tablesApproved": 1,
                    "namespaceId": "ns1",
                },
            ]
        )

        with patch("boto3.resource", return_value=mock_resource):
            result = list_datasources(request, "ns1")

        assert result == []

    def test_excludes_document_s3_source(self):
        from coa_ontology.induce_catalog import list_datasources

        request, mock_resource = _make_request(
            [
                {
                    "PK": "NS#ns1",
                    "SK": "SRC#doc1",
                    "name": "my-docs",
                    "status": "COMPLETED",
                    "sourceType": "DOCUMENTS",
                    "sourceSubType": "S3",
                    "tablesDiscovered": 0,
                    "tablesApproved": 0,
                    "namespaceId": "ns1",
                },
            ]
        )

        with patch("boto3.resource", return_value=mock_resource):
            result = list_datasources(request, "ns1")

        assert result == []

    def test_excludes_local_upload_source(self):
        from coa_ontology.induce_catalog import list_datasources

        request, mock_resource = _make_request(
            [
                {
                    "PK": "NS#ns1",
                    "SK": "SRC#up1",
                    "name": "upload",
                    "status": "COMPLETED",
                    "sourceType": "DOCUMENTS",
                    "sourceSubType": "LOCAL_UPLOAD",
                    "tablesDiscovered": 0,
                    "tablesApproved": 0,
                    "namespaceId": "ns1",
                },
            ]
        )

        with patch("boto3.resource", return_value=mock_resource):
            result = list_datasources(request, "ns1")

        assert result == []

    def test_mixed_sources_only_returns_database(self):
        from coa_ontology.induce_catalog import list_datasources

        request, mock_resource = _make_request(
            [
                {
                    "PK": "NS#ns1",
                    "SK": "SRC#db1",
                    "name": "glue-db",
                    "status": "APPROVED",
                    "sourceType": "DATABASE",
                    "sourceSubType": "GLUE_DATABASE",
                    "tablesDiscovered": 10,
                    "tablesApproved": 8,
                    "namespaceId": "ns1",
                },
                {
                    "PK": "NS#ns1",
                    "SK": "SRC#doc1",
                    "name": "s3-docs",
                    "status": "COMPLETED",
                    "sourceType": "DOCUMENTS",
                    "sourceSubType": "S3",
                    "tablesDiscovered": 0,
                    "tablesApproved": 0,
                    "namespaceId": "ns1",
                },
                {
                    "PK": "NS#ns1",
                    "SK": "SRC#db2",
                    "name": "jdbc-db",
                    "status": "APPROVED",
                    "sourceType": "DATABASE",
                    "sourceSubType": "JDBC_DATABASE",
                    "tablesDiscovered": 5,
                    "tablesApproved": 5,
                    "namespaceId": "ns1",
                },
            ]
        )

        with patch("boto3.resource", return_value=mock_resource):
            result = list_datasources(request, "ns1")

        assert len(result) == 2
        ids = {r["datasourceId"] for r in result}
        assert ids == {"db1", "db2"}

    def test_returns_empty_when_no_table_configured(self):
        """Returns empty list when table name is not configured."""
        from coa_ontology.induce_catalog import list_datasources

        request = MagicMock()
        request.app.state.config = {}

        result = list_datasources(request, "ns1")

        assert result == []
