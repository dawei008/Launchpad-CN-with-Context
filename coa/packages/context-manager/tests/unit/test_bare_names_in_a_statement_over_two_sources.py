# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A table name without a schema in a statement that spans two sources, one of them with several schemas.

A statement over two sources is given catalogs after it was judged
(``table_qualifier.prepare_execution_sql``): each table name gets the catalog and
the schema of the source the retrieval placed it in. A retrieved table carries
no schema. Writing the first schema a scan discovered would, with ``staging``
first and an unscanned ``staging.customers`` beside the registered
``public.customers``, answer a caller without a restriction from the table
nobody registered, without an error.

So the strategy has the judgement a name alone on its source gets
(``CompositeQueryExecutor.schema_named``) made for each source of the statement
before the catalogs are added: registered in one schema, that schema; in two or
more, or in none, or the registry unreadable, 400 and "write it as schema.table".

Real strategy, firewall, registry reader, router, Athena executor; the generator
is a stand-in that returns the statement and the retrieval's placement.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from coa_common.metadata_store.testing import mock_metadata_store_table
from coa_serve.exceptions import AccessDeniedError, AmbiguousReferenceError
from coa_serve.schema_visibility import SchemaVisibility, client_error_message
from coa_serve.tier2.nl_to_sql.sql_generator import _resolve_data_source_from_table_sources
from coa_serve.tier2.nl_to_sql.strategy import NLtoSQLStrategy
from coa_serve.tier2.registered_relations import RegisteredRelations

from .registered_relations_lab import ROOT, Lab
from .test_not_a_data_query import NS, _context

pytestmark = [pytest.mark.unit, pytest.mark.registered_relations]

# What retrieval placed: one table of each source.
RETRIEVED = {"orders": "ds-glue", "customers": "ds-fed"}
JOIN = "SELECT c.name FROM orders AS o JOIN customers AS c ON c.id = o.customer_id"
RESTRICTED = {
    "a column denylist": {"columnDenylist": {"customers": ["ssn"]}},
    "a table allowlist": {"tableAllowlist": ["orders", "customers"]},
}
EACH_RESTRICTION = pytest.mark.parametrize("grant", sorted(RESTRICTED))
REGISTERED = [(ROOT, "sales", "orders"), ("fedcat", "public", "customers")]


@pytest.fixture
def lab(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_metadata_store_table():
        lab = Lab()
        lab.source("ds-glue", athenaDatabase="sales")
        lab.approve("ds-glue", "sales", "orders")
        yield lab


def _federated(lab: Lab, schemas: list[str]) -> None:
    lab.source("ds-fed", athenaDataCatalogName="fedcat", sourceSubType="JDBC_DATABASE", discoveredSchemas=schemas)


def _twin_first(lab: Lab) -> None:
    """``public.customers`` approved; ``staging`` was discovered first and holds a twin nobody scanned."""
    _federated(lab, ["staging", "public"])
    lab.approve("ds-fed", "public", "customers")
    lab.approve("ds-fed", "staging", "loads")
    lab.unscanned("ds-fed", "staging", "customers")


def _strategy(lab: Lab, sql: str = JOIN) -> NLtoSQLStrategy:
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


async def _ask(lab: Lab, grant: dict, sql: str = JOIN):
    return await _strategy(lab, sql).resolve("names of customers with an order", NS, _context(lab.profile(**grant)))


async def test_a_caller_without_a_restriction_reads_the_registered_table(lab):
    _twin_first(lab)

    result = await _ask(lab, {})

    assert result is not None, "the question was not answered"
    assert sorted(lab.reads()) == sorted(REGISTERED), lab.runs
    assert '"fedcat"."public".customers' in lab.runs[0]["sql"]


@EACH_RESTRICTION
async def test_a_caller_with_a_restriction_is_answered(lab, grant):
    _twin_first(lab)

    result = await _ask(lab, RESTRICTED[grant])

    assert result is not None, "the question was not answered"
    assert sorted(lab.reads()) == sorted(REGISTERED), lab.runs


async def test_a_table_registered_in_the_second_schema_only_is_found(lab):
    """No twin: the first discovered schema simply does not hold the table."""
    _federated(lab, ["staging", "public"])
    lab.approve("ds-fed", "public", "customers")
    lab.approve("ds-fed", "staging", "loads")

    await _ask(lab, {})

    assert sorted(lab.reads()) == sorted(REGISTERED), lab.runs


@pytest.mark.parametrize("grant", [{}, *RESTRICTED.values()], ids=["no restriction", *RESTRICTED])
async def test_a_name_registered_in_two_schemas_is_refused(lab, grant):
    _federated(lab, ["hr", "sales_app"])
    lab.approve("ds-fed", "sales_app", "customers")
    lab.approve("ds-fed", "hr", "customers", fmt="VIEW")

    with pytest.raises(AmbiguousReferenceError) as refused:
        await _ask(lab, grant)

    assert "hr, sales_app" in str(refused.value) and "schema.table" in str(refused.value)
    assert lab.runs == []
    # What a caller with a restriction is shown of it: no table, no schema.
    shown = client_error_message(
        "AmbiguousReferenceError", str(refused.value), SchemaVisibility(source=True, ontology=True, restricted=True)
    )
    assert "customers" not in shown and "sales_app" not in shown and "schema.table" in shown


async def test_a_name_registered_in_no_schema_is_refused(lab):
    _federated(lab, ["staging", "public"])
    lab.approve("ds-fed", "staging", "loads")
    lab.unscanned("ds-fed", "staging", "customers")

    with pytest.raises(AmbiguousReferenceError, match="not a registered table of the data source"):
        await _ask(lab, {})

    assert lab.runs == []


async def test_a_registry_that_cannot_be_read_refuses_the_statement(lab):
    _twin_first(lab)
    lab.catalog.relations = AsyncMock(return_value=RegisteredRelations.unknown())

    with pytest.raises(AmbiguousReferenceError, match="could not be read"):
        await _ask(lab, {})

    assert lab.runs == []


async def test_the_schema_a_statement_names_is_kept(lab):
    _twin_first(lab)
    lab.approve("ds-fed", "staging", "customers")
    sql = "SELECT c.name FROM orders AS o JOIN staging.customers AS c ON c.id = o.customer_id"

    await _ask(lab, {}, sql)

    assert sorted(lab.reads()) == [(ROOT, "sales", "orders"), ("fedcat", "staging", "customers")], lab.runs


@EACH_RESTRICTION
async def test_the_twin_named_by_its_schema_stays_refused_for_a_caller_with_a_restriction(lab, grant):
    _twin_first(lab)
    sql = "SELECT c.name FROM orders AS o JOIN staging.customers AS c ON c.id = o.customer_id"

    with pytest.raises(AccessDeniedError):
        await _ask(lab, RESTRICTED[grant], sql)

    assert lab.runs == []


async def test_a_source_with_one_schema_gets_the_statement_it_got_before(lab):
    """The schema is the source's one schema, written by the step that adds the catalogs."""
    _federated(lab, ["public"])
    lab.approve("ds-fed", "public", "customers")
    lab.catalog.relations = AsyncMock(side_effect=AssertionError("the registry is not asked"))

    await _ask(lab, {})

    assert lab.runs[0]["sql"].startswith(
        'SELECT c.name FROM "awsdatacatalog"."sales".orders AS o JOIN "fedcat"."public".customers AS c '
        "ON c.id = o.customer_id"
    ), lab.runs


class TestTheRetrievalSpansSourcesAndTheStatementNamesOne:
    """Retrieval mixes sources on purpose; the writer then often reads the tables of one.

    Such a statement is handed to the executor as written, with the source its tables
    are placed in. Its bare name gets the schema it is registered in on that source,
    and is not left to the engine: the first schema of the search path, or the first
    a scan found.
    """

    COUNT = "SELECT COUNT(*) AS n FROM customers"

    def _direct(self, lab: Lab, engine: str) -> tuple[str, str, str]:
        lab.items[:] = [i for i in lab.items if i["sourceId"] != "ds-fed"]
        lab.source("ds-fed", engine=engine, discoveredSchemas=["staging", "public"])
        lab.approve("ds-fed", "public", "customers")
        lab.approve("ds-fed", "staging", "loads")
        lab.unscanned("ds-fed", "staging", "customers")
        return ("direct:ds-fed", "public", "customers")

    @pytest.mark.parametrize("grant", [{}, *RESTRICTED.values()], ids=["no restriction", *RESTRICTED])
    async def test_on_a_federated_source_the_registered_table_is_read(self, lab, grant):
        _twin_first(lab)

        result = await _ask(lab, grant, self.COUNT)

        assert result is not None, "the question was not answered"
        assert lab.reads() == [("fedcat", "public", "customers")], lab.runs

    @pytest.mark.parametrize("engine", ["POSTGRESQL", "REDSHIFT"])
    @pytest.mark.parametrize("grant", [{}, *RESTRICTED.values()], ids=["no restriction", *RESTRICTED])
    async def test_on_a_directly_connected_source_the_registered_table_is_read(self, lab, engine, grant):
        registered = self._direct(lab, engine)

        result = await _ask(lab, grant, self.COUNT)

        assert result is not None, "the question was not answered"
        assert lab.reads() == [registered], lab.runs

    async def test_a_name_registered_in_two_schemas_is_refused(self, lab):
        _twin_first(lab)
        lab.approve("ds-fed", "staging", "customers")

        with pytest.raises(AmbiguousReferenceError, match="public, staging"):
            await _ask(lab, {}, self.COUNT)

        assert lab.runs == []

    async def test_a_statement_on_the_glue_source_is_handed_on_as_written(self, lab):
        _twin_first(lab)

        await _ask(lab, {}, "SELECT COUNT(*)   AS n FROM orders")

        assert lab.runs[0]["sql"].startswith("SELECT COUNT(*)   AS n FROM orders"), lab.runs
        assert lab.reads() == [(ROOT, "sales", "orders")]
