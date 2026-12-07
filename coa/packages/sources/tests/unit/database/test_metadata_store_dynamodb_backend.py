# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Scan write, readers, enrichment write-back and the bulk-review loader on the DynamoDB metadata store.

Every test goes through the module's own construction point, on a moto table.

All ``coa_*`` imports happen inside the ``m`` fixture, at test time, the way
the neighbouring tests import inside their test functions:
``api/test_sources_handler.py`` re-imports ``coa_common`` in a fixture, so a
class imported when this file is collected would not be the class the modules
under test use afterwards.
"""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

pytestmark = pytest.mark.unit

_NAMESPACE_ID = "5f0e84a0-e29b-41d4-a716-4466554400ab"
_SOURCE_ID = "src-db-001"
_OTHER_SOURCE_ID = "src-db-002"
_TABLE_NAME = "test-metadata-store"


@pytest.fixture
def m(monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    """The modules under test and a project in a moto-backed metadata table."""
    from coa_common import domain_models
    from coa_common.metadata_store import reader
    from coa_common.metadata_store.testing import mock_metadata_store_table
    from coa_sources.database import metadata_writer
    from coa_sources.database.bulk_review import worker
    from coa_sources.database.enrichment import table_enricher

    monkeypatch.setenv("METADATA_STORE_TABLE_NAME", _TABLE_NAME)
    # moto's TransactWriteItems is not thread-safe (it deep-copies the table
    # while other threads write), so the scan writer runs single-threaded here.
    monkeypatch.setenv("METADATA_WRITE_PARALLELISM", "1")
    with (
        mock_metadata_store_table(_TABLE_NAME),
        # These modules read the region when first imported, which can be
        # before this package's conftest pins it for moto.
        patch.object(reader, "AWS_REGION", "us-east-1"),
        patch.object(metadata_writer, "AWS_REGION", "us-east-1"),
        patch.object(table_enricher, "AWS_REGION", "us-east-1"),
        patch.object(worker, "_AWS_REGION", "us-east-1"),
    ):
        store = worker._build_smus_client()
        yield SimpleNamespace(
            models=domain_models,
            reader=reader,
            writer=metadata_writer,
            worker=worker,
            enricher=table_enricher,
            store=store,
            project=store.create_project(name=_NAMESPACE_ID).project_id,
        )


def _table(
    m: SimpleNamespace, name: str, *, source_id: str = _SOURCE_ID, description: str = "", columns: int = 2
) -> Any:
    return m.models.Table(
        name=name,
        database="sales",
        data_source_id=f"DS#{source_id}",
        business_metadata=m.models.BusinessMetadata(description=description),
        columns=[m.models.Column(name=f"c{i}", data_type="string") for i in range(columns)],
    )


def _scan(m: SimpleNamespace, source_id: str, names: list[str], **kwargs: Any) -> dict[str, Any]:
    return m.writer.write_to_metadata_store(
        project_id=m.project,
        metadata=m.models.DiscoveredMetadata(tables=[_table(m, n, source_id=source_id, **kwargs) for n in names]),
        data_source_id=f"DS#{source_id}",
    )


class TestConstructionPoints:
    def test_bulk_review_worker_builds_the_dynamodb_store(self, m):
        assert type(m.store).__name__ == "DynamoDBMetadataStore"

    def test_reader_builds_the_dynamodb_store(self, m):
        assert type(m.reader._client()).__name__ == "DynamoDBMetadataStore"


class TestScanWrite:
    def test_first_scan_creates_and_rescan_revises(self, m):
        names = [f"t{i:03d}" for i in range(120)]

        first = _scan(m, _SOURCE_ID, names)
        second = _scan(m, _SOURCE_ID, names, description="rescanned")

        assert first == {"assets_created": 120, "assets_revised": 0}
        # The map is read right after the first scan's writes: nothing is created twice.
        assert second == {"assets_created": 0, "assets_revised": 120}
        listed = m.store.search_assets(project_id=m.project, search_text=f"DS#{_SOURCE_ID}", max_results=50)
        assert len(listed.items) == 50
        assert listed.next_token

    def test_sources_do_not_see_each_others_assets(self, m):
        _scan(m, _SOURCE_ID, ["orders", "customers"])
        _scan(m, _OTHER_SOURCE_ID, ["orders"])

        names = m.reader.read_asset_names_for_datasource
        assert sorted(names(m.project, _SOURCE_ID)) == ["sales.customers", "sales.orders"]
        assert sorted(names(m.project, _OTHER_SOURCE_ID)) == ["sales.orders"]

    def test_a_table_too_large_to_store_fails_the_scan_and_names_the_table(self, m):
        """Nothing is truncated: the oversized table is reported, the others are written."""
        import base64
        import os

        huge = _table(m, "huge")
        huge.business_metadata.description = base64.b64encode(os.urandom(600_000)).decode()

        with pytest.raises(RuntimeError, match=r"Failed to write 1 asset\(s\).*sales\.huge"):
            m.writer.write_to_metadata_store(
                project_id=m.project,
                metadata=m.models.DiscoveredMetadata(tables=[_table(m, "small"), huge]),
                data_source_id=f"DS#{_SOURCE_ID}",
            )

        assert list(m.reader.read_asset_names_for_datasource(m.project, _SOURCE_ID)) == ["sales.small"]


class TestReaders:
    def test_tables_read_back_as_written(self, m):
        _scan(m, _SOURCE_ID, ["orders", "customers"], description="a table", columns=3)

        tables = m.reader.read_assets_for_datasource(m.project, _SOURCE_ID)

        assert sorted(t.table_id for t in tables) == ["sales.customers", "sales.orders"]
        assert all(len(t.columns) == 3 for t in tables)
        assert all(t.business_metadata.description == "a table" for t in tables)

    def test_single_table_read(self, m):
        _scan(m, _SOURCE_ID, ["orders"], columns=4)
        asset_id = m.reader.read_asset_names_for_datasource(m.project, _SOURCE_ID)["sales.orders"]

        table = m.reader.read_table_for_asset(asset_id, f"DS#{_SOURCE_ID}:sales.orders", _SOURCE_ID)

        assert table is not None
        assert [c.name for c in table.columns] == ["c0", "c1", "c2", "c3"]


class TestEnrichmentWriteBack:
    def test_enriched_tables_are_written_as_revisions(self, m):
        _scan(m, _SOURCE_ID, ["orders"])
        enriched = _table(m, "orders", description="Customer orders, one row per order")

        m.enricher._write_enriched_assets([enriched], m.project)

        [table] = m.reader.read_assets_for_datasource(m.project, _SOURCE_ID)
        assert table.business_metadata.description == "Customer orders, one row per order"
        asset = m.store.find_asset_by_name(project_id=m.project, name=f"DS#{_SOURCE_ID}:sales.orders")
        assert m.store.get_asset_forms(asset_id=asset.asset_id)["revision"] == "2"


class TestBulkReviewLoader:
    def test_token_continues_in_a_later_invocation(self, m):
        _scan(m, _SOURCE_ID, [f"t{i:03d}" for i in range(70)])

        first, token = m.worker._load_asset_page(
            m.worker._build_smus_client(), m.project, _SOURCE_ID, start_token=None, budget=10, deadline=None
        )
        assert len(first) == 50
        assert token
        # A new invocation builds a new client and resumes from the queued token.
        rest, end = m.worker._load_asset_page(
            m.worker._build_smus_client(), m.project, _SOURCE_ID, start_token=token, budget=1000, deadline=None
        )

        assert end is None
        assert sorted(a["asset_name"] for a in [*first, *rest]) == [
            f"DS#{_SOURCE_ID}:sales.t{i:03d}" for i in range(70)
        ]
