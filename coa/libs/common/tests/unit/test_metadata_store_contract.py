# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Runs the contract suite against the metadata store on moto."""

from __future__ import annotations

from collections.abc import Callable, Iterator

import pytest
from coa_common.metadata_store import DynamoDBMetadataStore, MetadataStoreClient
from coa_common.metadata_store.testing import DEFAULT_METADATA_TABLE, mock_metadata_store_table
from metadata_store_contract import MetadataStoreContract

REGION = "us-east-1"


@pytest.mark.unit
class TestContractOnDynamoDBStoreOverMoto(MetadataStoreContract):
    """``DynamoDBMetadataStore`` on a moto table."""

    @pytest.fixture
    def table(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[object]:
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
        monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
        with mock_metadata_store_table(region=REGION) as table:
            yield table

    @pytest.fixture
    def store_factory(self, table: object) -> Callable[[], MetadataStoreClient]:
        return lambda: DynamoDBMetadataStore(table_name=DEFAULT_METADATA_TABLE, region_name=REGION)

    @pytest.fixture
    def store(self, store_factory: Callable[[], MetadataStoreClient]) -> MetadataStoreClient:
        return store_factory()
