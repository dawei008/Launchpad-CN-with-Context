# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""NL->SQL, retrieval spans two sources, the statement stays bare.

``NLtoSQLStrategy._runs_on`` tells the registry no source when the
retrieved tables span sources ("each reference gets its own catalog from the
retrieval's placement"). ``_prepare_sql`` qualifies only when the tables the
STATEMENT names span two targets in the retrieval's map. A statement that names
a table the retrieval did not place (or tables of one placed source plus an
unplaced one) is left bare and handed to the executor with the source the
retrieval resolved, or the one the caller sent.

ds-a approved ``sales.customers``; ds-b approved ``public.tickets`` and holds an
unapproved ``public.customers``.
"""

from __future__ import annotations

import contextlib
from unittest.mock import AsyncMock, MagicMock

import pytest
from coa_common.metadata_store.testing import mock_metadata_store_table
from coa_serve.tier2.nl_to_sql.sql_generator import _resolve_data_source_from_table_sources
from coa_serve.tier2.nl_to_sql.strategy import NLtoSQLStrategy

from .registered_relations_lab import Lab
from .test_not_a_data_query import NS, _context

pytestmark = [pytest.mark.unit, pytest.mark.registered_relations]

GRANTS = {
    "columns": {"columnDenylist": {"customers": ["ssn"]}},
    "tables": {"tableAllowlist": ["customers", "tickets"]},
}
# What retrieval placed: one table of each source. ``customers`` was not retrieved.
RETRIEVED = {"orders": "ds-a", "tickets": "ds-b"}


@pytest.fixture
def lab(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_metadata_store_table():
        lab = Lab()
        lab.source("ds-a", athenaDatabase="sales")
        lab.source("ds-b", engine="POSTGRESQL", discoveredSchemas=["public"])
        lab.approve("ds-a", "sales", "customers")
        lab.approve("ds-a", "sales", "orders")
        lab.approve("ds-b", "public", "tickets")
        lab.reject("ds-b", "public", "customers")
        yield lab


def _strategy(lab: Lab, sql: str) -> NLtoSQLStrategy:
    result = MagicMock()
    result.sql = sql
    result.error = None
    result.confidence = 0.9
    result.retrieved_tables = list(RETRIEVED)
    result.expanded_tables = list(RETRIEVED)
    result.trace_steps = []
    # As the generator resolves it: from the tables the statement names, in the retrieval's map.
    result.data_source_id = _resolve_data_source_from_table_sources(sql, RETRIEVED)
    result.table_sources = RETRIEVED
    result.table_candidates = {}
    generator = AsyncMock()
    generator.generate.return_value = result
    return NLtoSQLStrategy(
        sql_generator=generator,
        firewall=lab.firewall,
        query_executor=lab.router,
        oss_ontology_index="idx",
        max_shots=1,
        sources_registry=lab.sources,
    )


@pytest.mark.parametrize("grant", sorted(GRANTS))
async def test_a_join_with_a_placed_table_of_the_other_source(lab, grant):
    """No option from the caller: ``tickets`` routes the statement to ds-b, ``customers`` goes with it."""
    sql = "SELECT c.tax_code FROM customers c JOIN tickets t ON t.customer_id = c.id"
    # A refusal is as good as a statement that never ran.
    with contextlib.suppress(Exception):
        await _strategy(lab, sql).resolve("tax codes per ticket", NS, _context(lab.profile(**GRANTS[grant])))

    assert lab.leaks() == [], lab.runs


@pytest.mark.parametrize("grant", sorted(GRANTS))
async def test_the_option_the_caller_sends(lab, grant):
    """``customers`` alone: retrieval resolves no source, ``options.dataSourceId`` names ds-b."""
    context = _context(lab.profile(**GRANTS[grant]))
    context.options["dataSourceId"] = "ds-b"
    # A refusal is as good as a statement that never ran.
    with contextlib.suppress(Exception):
        await _strategy(lab, "SELECT tax_code FROM customers").resolve("tax codes", NS, context)

    assert lab.leaks() == [], lab.runs
