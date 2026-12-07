# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Qualification after authorization must not name a relation the registry never saw.

ds-a approved ``sales.customers`` and ``sales.orders``. ds-b approved
``ops.tickets``; its ``ops.customers`` is REJECTED (or withdrawn after the
ontology index was built), and the index still attributes the bare name
``customers`` to ds-b. The firewall accepts the bare ``customers`` because ds-a
registered it; ``prepare_execution_sql`` then writes ``"awsdatacatalog"."ops"."customers"``.
"""

from __future__ import annotations

import contextlib
from unittest.mock import AsyncMock, MagicMock

import pytest
from coa_common.metadata_store.testing import mock_metadata_store_table
from coa_serve.tier2.nl_to_sql.strategy import NLtoSQLStrategy

from .registered_relations_lab import Lab
from .test_not_a_data_query import NS, _context

pytestmark = [pytest.mark.unit, pytest.mark.registered_relations]

GRANTS = {
    "columns": {"columnDenylist": {"customers": ["ssn"]}},
    "tables": {"tableAllowlist": ["customers", "orders"]},
}


@pytest.fixture
def lab(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_metadata_store_table():
        yield Lab()


def _result(sql: str, table_sources: dict, source: str = ""):
    result = MagicMock()
    result.sql = sql
    result.error = None
    result.confidence = 0.9
    result.retrieved_tables = list(table_sources)
    result.expanded_tables = list(table_sources)
    result.trace_steps = []
    result.data_source_id = source
    result.table_sources = table_sources
    result.table_candidates = {}
    return result


@pytest.mark.parametrize("grant", sorted(GRANTS))
async def test_the_qualified_text_reads_only_approved_relations(lab, grant):
    lab.source("ds-a", athenaDatabase="sales")
    lab.source("ds-b", athenaDatabase="ops")
    lab.approve("ds-a", "sales", "customers")
    lab.approve("ds-a", "sales", "orders")
    lab.approve("ds-b", "ops", "tickets")
    lab.reject("ds-b", "ops", "customers")

    sql = "SELECT c.tax_code FROM customers c JOIN orders o ON o.customer_id = c.id"
    generator = AsyncMock()
    generator.generate.return_value = _result(sql, {"customers": "ds-b", "orders": "ds-a"})
    strategy = NLtoSQLStrategy(
        sql_generator=generator,
        firewall=lab.firewall,
        query_executor=lab.router,
        oss_ontology_index="idx",
        max_shots=1,
        sources_registry=lab.sources,
    )
    # A refusal is as good as a statement that never ran.
    with contextlib.suppress(Exception):
        await strategy.resolve("tax codes per order", NS, _context(lab.profile(**GRANTS[grant])))

    assert lab.leaks() == [], lab.runs


@pytest.mark.parametrize("grant", sorted(GRANTS))
async def test_a_statement_that_spans_two_sources_still_runs_when_everything_is_registered(lab, grant):
    """The control: the text Athena gets names each relation with its catalog and schema, and both are approved."""
    lab.source("ds-a", athenaDatabase="sales")
    lab.source("ds-b", athenaDatabase="ops")
    lab.approve("ds-a", "sales", "orders")
    lab.approve("ds-b", "ops", "customers")

    sql = "SELECT c.name, o.amount FROM customers c JOIN orders o ON o.customer_id = c.id"
    generator = AsyncMock()
    generator.generate.return_value = _result(sql, {"customers": "ds-b", "orders": "ds-a"})
    strategy = NLtoSQLStrategy(
        sql_generator=generator,
        firewall=lab.firewall,
        query_executor=lab.router,
        oss_ontology_index="idx",
        max_shots=1,
        sources_registry=lab.sources,
    )

    await strategy.resolve("amounts per customer", NS, _context(lab.profile(**GRANTS[grant])))

    assert len(lab.runs) == 1
    assert {(schema, table) for _, schema, table in lab.reads()} == {("ops", "customers"), ("sales", "orders")}
    assert lab.leaks() == []
