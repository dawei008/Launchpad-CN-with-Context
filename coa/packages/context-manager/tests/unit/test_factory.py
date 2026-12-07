# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Unit tests for the client protocols and ClientSet."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from coa_serve.clients.base import (
    ClientSet,
    GraphClient,
    QueryExecutor,
    VectorClient,
)


@pytest.mark.unit
class TestProtocolConformance:
    """Verify concrete implementations satisfy the protocol contracts."""

    def test_neptune_is_graph_client(self):
        from coa_serve.clients.neptune import NeptuneGraphClient

        client: GraphClient = NeptuneGraphClient(endpoint="test.neptune.amazonaws.com")
        assert isinstance(client, GraphClient)

    def test_opensearch_is_vector_client(self):
        from coa_serve.clients.opensearch import OpenSearchVectorClient

        client: VectorClient = OpenSearchVectorClient(endpoint="vpc-test.es.amazonaws.com")
        assert isinstance(client, VectorClient)

    @patch("coa_serve.clients.source_db.boto3")
    def test_source_db_is_query_executor(self, mock_boto3):
        from coa_serve.clients.source_db import SourceDBQueryExecutor

        client: QueryExecutor = SourceDBQueryExecutor(data_sources_table="test-table")
        assert isinstance(client, QueryExecutor)


@pytest.mark.unit
class TestClientSet:
    async def test_close_calls_client_close_methods(self):
        mock_graph = AsyncMock()
        mock_vector = AsyncMock()
        mock_llm = AsyncMock()
        mock_executor = AsyncMock()

        clients = ClientSet(
            graph=mock_graph,
            vector=mock_vector,
            llm=mock_llm,
            query_executor=mock_executor,
        )
        await clients.close()
        mock_graph.close.assert_called_once()
        mock_vector.close.assert_called_once()
        mock_llm.close.assert_called_once()
        mock_executor.close.assert_called_once()

    async def test_close_continues_on_error(self):
        mock_graph = AsyncMock()
        mock_graph.close = AsyncMock(side_effect=RuntimeError("graph close failed"))
        mock_vector = AsyncMock()
        mock_llm = AsyncMock()
        mock_executor = AsyncMock()

        clients = ClientSet(
            graph=mock_graph,
            vector=mock_vector,
            llm=mock_llm,
            query_executor=mock_executor,
        )
        await clients.close()
        mock_vector.close.assert_called_once()
        mock_llm.close.assert_called_once()
        mock_executor.close.assert_called_once()
