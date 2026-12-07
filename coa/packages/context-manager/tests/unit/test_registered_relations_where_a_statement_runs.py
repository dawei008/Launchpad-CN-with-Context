# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""End to end: the relation an engine reads for a restricted caller's statement.

Real firewall, real registry reader (moto metadata table), real router
(CompositeQueryExecutor) and real Athena executor up to the API call; toy engines
(``registered_relations_lab.Lab``) that also hold relations the data domain never approved.
Each test asserts the safe behaviour: no engine reads an unapproved relation.
"""

from __future__ import annotations

import pytest
from coa_common.metadata_store.testing import mock_metadata_store_table

from .registered_relations_lab import Lab

pytestmark = [pytest.mark.unit, pytest.mark.registered_relations]

GRANTS = {
    "columns": {"columnDenylist": {"customers": ["ssn"]}},
    "tables": {"tableAllowlist": ["customers"]},
}
EACH_GRANT = pytest.mark.parametrize("grant", sorted(GRANTS))
THE_COPY = "SELECT tax_code FROM customers"


@pytest.fixture
def lab(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.delenv("ATHENA_DATABASE", raising=False)
    with mock_metadata_store_table():
        yield Lab()


class TestControls:
    """The lab is not vacuous: an approved table is read, the view nobody scanned is refused."""

    @EACH_GRANT
    async def test_an_approved_table_is_read_on_athena_and_on_postgresql(self, lab, grant):
        lab.source("ds-a", athenaDatabase="sales")
        lab.source("ds-pg", engine="POSTGRESQL", discoveredSchemas=["public"])
        lab.approve("ds-a", "sales", "customers")
        lab.approve("ds-pg", "public", "tickets")

        await lab.metric("SELECT name FROM customers", GRANTS[grant], "ds-a")
        await lab.metric("SELECT id FROM tickets", {"tableAllowlist": ["tickets"]}, "ds-pg")

        assert [r["engine"] for r in lab.runs] == ["athena", "POSTGRESQL"]
        assert lab.reads() == [("awsdatacatalog", "sales", "customers"), ("direct:ds-pg", "public", "tickets")]
        assert lab.leaks() == []

    @EACH_GRANT
    async def test_the_unscanned_view_is_refused(self, lab, grant):
        lab.source("ds-a", athenaDatabase="sales")
        lab.approve("ds-a", "sales", "customers")
        lab.glue("sales", "customers_v")

        await lab.metric("SELECT tax_code FROM customers_v", GRANTS[grant], "ds-a")
        await lab.service("SELECT tax_code FROM sales.customers_v", GRANTS[grant], "ds-a")

        assert lab.runs == []


class TestF1ABareNameRunsOnAnotherSource:
    """Approved in ds-a; the statement is handed to ds-b, whose engine holds an unapproved relation of that name."""

    @EACH_GRANT
    @pytest.mark.parametrize("other", ["rejected", "unscanned"])
    async def test_direct_postgresql(self, lab, grant, other):
        lab.source("ds-a", athenaDatabase="sales")
        lab.source("ds-b", engine="POSTGRESQL", discoveredSchemas=["public"])
        lab.approve("ds-a", "sales", "customers")
        lab.approve("ds-b", "public", "tickets")
        (lab.reject if other == "rejected" else lab.unscanned)("ds-b", "public", "customers")

        await lab.service(THE_COPY, GRANTS[grant], "ds-b")

        assert lab.leaks() == [], lab.runs

    @EACH_GRANT
    async def test_another_glue_database_on_athena(self, lab, grant):
        lab.source("ds-a", athenaDatabase="sales")
        lab.source("ds-b", athenaDatabase="ops")
        lab.approve("ds-a", "sales", "customers")
        lab.approve("ds-b", "ops", "tickets")
        lab.reject("ds-b", "ops", "customers")

        await lab.service(THE_COPY, GRANTS[grant], "ds-b")

        assert lab.leaks() == [], lab.runs

    @EACH_GRANT
    async def test_a_source_id_that_names_no_source_runs_in_the_default_glue_database(self, lab, grant):
        lab.source("ds-a", athenaDatabase="sales")
        lab.approve("ds-a", "sales", "customers")
        lab.glue("default", "customers")

        await lab.service(THE_COPY, GRANTS[grant], "no-such-source")

        assert lab.leaks() == [], lab.runs


class TestF2ASourceThatIsNotQueryable:
    """The metric path tells the registry its source; Athena then runs it in the ``default`` Glue database."""

    @EACH_GRANT
    async def test_metric(self, lab, grant):
        lab.source("ds-a", athenaDatabase="sales", queryable=False)
        lab.approve("ds-a", "sales", "customers")
        lab.glue("default", "customers")

        await lab.metric(THE_COPY, GRANTS[grant], "ds-a")

        assert lab.leaks() == [], lab.runs


class TestF3TheDefaultSchemaOfADirectEngine:
    """A bare name resolves in the engine's default schema, which need not be one the scan ingested."""

    @EACH_GRANT
    async def test_sql_server_default_schema(self, lab, grant):
        lab.source("ds-s", engine="SQLSERVER", discoveredSchemas=["sales"])
        lab.approve("ds-s", "sales", "customers")
        lab.unscanned("ds-s", "dbo", "customers")

        await lab.metric(THE_COPY, GRANTS[grant], "ds-s")

        assert lab.leaks() == [], lab.runs

    @EACH_GRANT
    async def test_mysql_connection_database(self, lab, grant):
        lab.source("ds-m", engine="MYSQL", databaseName="app", discoveredSchemas=["crm"])
        lab.approve("ds-m", "crm", "customers")
        lab.unscanned("ds-m", "app", "customers")

        await lab.metric(THE_COPY, GRANTS[grant], "ds-m")

        assert lab.leaks() == [], lab.runs


class TestF4ASchemaTwinOnPostgresql:
    """Schemas ``Sales`` and ``sales``: the bare name is matched with schema names lower-cased."""

    @EACH_GRANT
    async def test_both_schemas_scanned(self, lab, grant):
        lab.source("ds-pg", engine="POSTGRESQL", discoveredSchemas=["Sales", "sales"])
        lab.approve("ds-pg", "Sales", "customers")
        lab.approve("ds-pg", "sales", "orders")
        lab.reject("ds-pg", "sales", "customers")

        await lab.metric(THE_COPY, GRANTS[grant], "ds-pg")

        assert lab.leaks() == [], lab.runs

    @EACH_GRANT
    async def test_only_the_capital_schema_scanned(self, lab, grant):
        lab.source("ds-pg", engine="POSTGRESQL", discoveredSchemas=["Sales"])
        lab.approve("ds-pg", "Sales", "customers")
        lab.unscanned("ds-pg", "sales", "customers")

        await lab.metric(THE_COPY, GRANTS[grant], "ds-pg")

        assert lab.leaks() == [], lab.runs
