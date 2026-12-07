# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A table name written without a schema, on a source whose engine looks in several schemas.

PostgreSQL and Redshift look such a name up along the session's search path (the
schemas a scan discovered, in that order); Athena looks in the first discovered
schema of a source that has a catalog of its own. The engine takes the first
relation of that name it finds, registered in the data domain or not. So with
``staging.customers`` (nobody scanned it) before ``public.customers`` (registered
and approved), a bare name left to the engine means:

* a caller without a restriction is answered from ``staging.customers``, without
  an error;
* a caller with a table list or a column restriction is refused, with or without
  the twin (``name the schema it is registered in``), although the question names
  a registered table and the writers of statements are shown tables by name.

The router gives the name the schema it is registered in BEFORE the firewall
judges the statement (``CompositeQueryExecutor.schema_named``, as for MySQL and
SQL Server): one schema, written in front; more than one, refused with the schemas
named. On these sources a name registered in no schema is refused too, and told
to be written as ``schema.table``: which relation the engine would read for it
depends on the order of the schemas a scan found, and a source scanned again can
put another relation first. A source with one schema is not touched.

Real firewall, registry reader, router; toy engines that resolve a name the way
each engine does (``registered_relations_lab.Lab``).
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from coa_common.metadata_store.testing import mock_metadata_store_table
from coa_serve.clients.base import VectorClient, VectorHit
from coa_serve.exceptions import AmbiguousReferenceError
from coa_serve.schema_visibility import SchemaVisibility, client_error_message
from coa_serve.sql_execution import SqlExecutionStatus
from coa_serve.tier2.nl_to_sql.sql_generator import SQLGenerator
from coa_serve.tier2.nl_to_sql.strategy import NLtoSQLStrategy
from coa_serve.tier2.registered_relations import RegisteredRelations

from .registered_relations_lab import NS, Lab
from .test_not_a_data_query import _context
from .test_same_name_unregistered_relation import CUSTOMERS, QUESTION, _Writer

pytestmark = [pytest.mark.unit, pytest.mark.registered_relations]

EVERYONE: dict = {}
RESTRICTED = {
    "a column denylist": {"columnDenylist": {"customers": ["ssn"]}},
    "a table allowlist": {"tableAllowlist": ["customers"]},
}
EACH_RESTRICTION = pytest.mark.parametrize("grant", sorted(RESTRICTED))
COUNT = "SELECT COUNT(*) AS count_all FROM customers"

# The kinds of source on which a bare name is looked up in more than one schema,
# and where the toy engine files the relations of each.
SOURCES = {
    "postgresql": ({"engine": "POSTGRESQL"}, "direct:ds"),
    "redshift": ({"engine": "REDSHIFT"}, "direct:ds"),
    "federated": ({"athenaDataCatalogName": "fedcat", "sourceSubType": "JDBC_DATABASE"}, "fedcat"),
}
EACH_SOURCE = pytest.mark.parametrize("kind", sorted(SOURCES))


@pytest.fixture
def lab(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.delenv("ATHENA_DATABASE", raising=False)
    with mock_metadata_store_table():
        yield Lab()


def _source(lab: Lab, kind: str, schemas: list[str]) -> str:
    """A source of ``kind`` whose scan discovered ``schemas``, in that order; returns where its relations are held."""
    record, space = SOURCES[kind]
    lab.source("ds", discoveredSchemas=schemas, **record)
    return space


def _two_schemas(lab: Lab, kind: str) -> str:
    """``public.customers`` approved; ``staging`` comes first on the path and holds a twin nobody scanned."""
    space = _source(lab, kind, ["staging", "public"])
    lab.approve("ds", "public", "customers")
    lab.approve("ds", "staging", "loads")
    lab.unscanned("ds", "staging", "customers")
    return space


def _strategy(lab: Lab) -> NLtoSQLStrategy:
    vector = AsyncMock(spec=VectorClient)
    vector.search.return_value = [
        VectorHit(id="c", text=CUSTOMERS, score=0.9, metadata={"entity_type": "class", "data_source_id": "ds"})
    ]
    return NLtoSQLStrategy(
        sql_generator=SQLGenerator(llm_client=_Writer(), vector_client=vector),  # type: ignore[arg-type]
        firewall=lab.firewall,
        query_executor=lab.router,
        oss_ontology_index="idx",
        max_shots=1,
        sources_registry=lab.sources,
    )


class TestTheUnregisteredTwinIsNotRead:
    @EACH_SOURCE
    async def test_a_statement_of_a_caller_without_a_restriction_reads_the_registered_table(self, lab, kind):
        space = _two_schemas(lab, kind)

        out = await lab.service(COUNT, EVERYONE, "ds")

        assert out.status is SqlExecutionStatus.OK
        assert lab.reads() == [(space, "public", "customers")], lab.runs

    @EACH_SOURCE
    async def test_a_question_of_a_caller_without_a_restriction_reads_the_registered_table(self, lab, kind):
        space = _two_schemas(lab, kind)

        result = await _strategy(lab).resolve(QUESTION, NS, _context(lab.profile()))

        assert result is not None, "the question was not answered"
        assert lab.reads() == [(space, "public", "customers")], lab.runs

    @EACH_SOURCE
    async def test_a_metric_written_without_the_schema_reads_the_registered_table(self, lab, kind):
        space = _two_schemas(lab, kind)

        await lab.metric(COUNT, EVERYONE, "ds")

        assert lab.reads() == [(space, "public", "customers")], lab.runs


class TestACallerWithARestrictionIsAnswered:
    """Without a schema such a caller is answered too, on a source with several schemas."""

    @EACH_SOURCE
    @EACH_RESTRICTION
    async def test_a_statement_by_the_bare_name(self, lab, kind, grant):
        space = _two_schemas(lab, kind)

        out = await lab.service(COUNT, RESTRICTED[grant], "ds")

        assert out.status is SqlExecutionStatus.OK, out
        assert lab.reads() == [(space, "public", "customers")], lab.runs

    @EACH_SOURCE
    @EACH_RESTRICTION
    async def test_a_question(self, lab, kind, grant):
        space = _two_schemas(lab, kind)

        result = await _strategy(lab).resolve(QUESTION, NS, _context(lab.profile(**RESTRICTED[grant])))

        assert result is not None, "the question was not answered"
        assert lab.reads() == [(space, "public", "customers")], lab.runs

    @EACH_SOURCE
    @EACH_RESTRICTION
    async def test_without_any_twin_too(self, lab, kind, grant):
        space = _source(lab, kind, ["staging", "public"])
        lab.approve("ds", "public", "customers")
        lab.approve("ds", "staging", "loads")

        out = await lab.service(COUNT, RESTRICTED[grant], "ds")

        assert out.status is SqlExecutionStatus.OK, out
        assert lab.reads() == [(space, "public", "customers")], lab.runs

    @EACH_SOURCE
    async def test_the_denied_column_stays_denied(self, lab, kind):
        _two_schemas(lab, kind)

        out = await lab.service("SELECT ssn FROM customers", RESTRICTED["a column denylist"], "ds")

        assert out.status is SqlExecutionStatus.DENIED
        assert lab.runs == []

    @EACH_SOURCE
    async def test_a_table_outside_the_allowlist_stays_refused(self, lab, kind):
        _two_schemas(lab, kind)

        out = await lab.service("SELECT batch FROM loads", RESTRICTED["a table allowlist"], "ds")

        assert out.status is SqlExecutionStatus.DENIED
        assert lab.runs == []

    @EACH_SOURCE
    @EACH_RESTRICTION
    async def test_the_twin_named_by_its_schema_stays_refused(self, lab, kind, grant):
        _two_schemas(lab, kind)

        out = await lab.service("SELECT COUNT(*) FROM staging.customers", RESTRICTED[grant], "ds")

        assert out.status is SqlExecutionStatus.DENIED
        assert lab.runs == []


class TestTheRule:
    @EACH_SOURCE
    async def test_registered_in_one_schema_it_is_written_in_front_as_registered(self, lab, kind):
        _two_schemas(lab, kind)

        named = await lab.router.schema_named("SELECT c.id FROM customers AS c", namespace=NS, data_source_id="ds")

        assert named == 'SELECT c.id FROM "public".customers AS c'

    @EACH_SOURCE
    async def test_registered_in_two_schemas_it_is_refused_with_the_schemas_named(self, lab, kind):
        _source(lab, kind, ["staging", "public"])
        lab.approve("ds", "public", "customers")
        lab.approve("ds", "staging", "customers")

        with pytest.raises(AmbiguousReferenceError) as refused:
            await lab.router.schema_named(COUNT, namespace=NS, data_source_id="ds")

        assert "public, staging" in str(refused.value) and "schema.table" in str(refused.value)

    @EACH_SOURCE
    async def test_registered_in_none_it_is_refused_and_told_to_name_the_schema(self, lab, kind):
        space = _two_schemas(lab, kind)
        lab.unscanned("ds", "public", "not_scanned")

        with pytest.raises(AmbiguousReferenceError) as refused:
            await lab.router.schema_named("SELECT 1 FROM not_scanned", namespace=NS, data_source_id="ds")
        named = await lab.service("SELECT 1 FROM public.not_scanned", EVERYONE, "ds")

        assert "not a registered table" in str(refused.value) and "schema.table" in str(refused.value)
        # Named by its schema, a caller without a restriction reads it.
        assert named.status is SqlExecutionStatus.OK
        assert lab.reads() == [(space, "public", "not_scanned")]

    @EACH_SOURCE
    async def test_a_registry_that_cannot_be_read_refuses_the_bare_name(self, lab, kind):
        _two_schemas(lab, kind)
        lab.catalog.relations = AsyncMock(return_value=RegisteredRelations.unknown())

        out = await lab.service(COUNT, EVERYONE, "ds")

        assert out.status is SqlExecutionStatus.ERROR
        assert "could not be read" in out.reason and "schema.table" in out.reason
        assert lab.runs == []

    @EACH_SOURCE
    async def test_the_schema_a_statement_names_is_kept(self, lab, kind):
        _two_schemas(lab, kind)
        written = "SELECT batch   FROM staging.loads"

        assert await lab.router.schema_named(written, namespace=NS, data_source_id="ds") == written

    @EACH_SOURCE
    async def test_a_source_with_one_schema_gets_the_statement_as_written(self, lab, kind):
        space = _source(lab, kind, ["public"])
        lab.approve("ds", "public", "customers")
        written = "SELECT count(*)   FROM customers"

        assert await lab.router.schema_named(written, namespace=NS, data_source_id="ds") == written
        await lab.service(written, EVERYONE, "ds")
        assert lab.reads() == [(space, "public", "customers")]

    @EACH_SOURCE
    async def test_every_name_of_a_join_is_given_its_own_schema(self, lab, kind):
        space = _two_schemas(lab, kind)

        await lab.service("SELECT c.id FROM customers c JOIN loads l ON l.customer_id = c.id", EVERYONE, "ds")

        assert sorted(lab.reads()) == [(space, "public", "customers"), (space, "staging", "loads")], lab.runs

    async def test_the_sole_source_of_the_data_domain_is_found_without_being_named(self, lab):
        space = _two_schemas(lab, "federated")

        out = await lab.service(COUNT, EVERYONE)

        assert out.status is SqlExecutionStatus.OK
        assert lab.reads() == [(space, "public", "customers")], lab.runs

    async def test_a_glue_database_is_one_schema_and_its_statement_is_not_touched(self, lab):
        lab.source("ds-glue", athenaDatabase="sales")
        lab.approve("ds-glue", "sales", "customers")
        written = "SELECT count(*)   FROM customers"

        assert await lab.router.schema_named(written, namespace=NS, data_source_id="ds-glue") == written

    async def test_the_table_of_another_source_is_not_taken_for_this_one_s(self, lab):
        _source(lab, "postgresql", ["staging", "public"])
        lab.approve("ds", "staging", "loads")
        lab.source("ds-other", engine="POSTGRESQL", discoveredSchemas=["crm", "erp"])
        lab.approve("ds-other", "crm", "customers")

        with pytest.raises(AmbiguousReferenceError, match="not a registered table of the data source"):
            await lab.router.schema_named(COUNT, namespace=NS, data_source_id="ds")

    @pytest.mark.parametrize("kind", ["postgresql", "redshift"])
    async def test_the_engine_is_handed_the_schema_in_its_own_dialect(self, lab, kind):
        """What the adapter of each engine is given: the registered schema quoted, the name as the writer wrote it."""
        _source(lab, kind, ["staging", "Sales"])
        lab.approve("ds", "Sales", "customers")
        lab.approve("ds", "staging", "loads")

        await lab.service(
            "SELECT c.name, COUNT(*) AS n FROM customers AS c JOIN loads AS l ON l.customer_id = c.id "
            "WHERE c.name <> 'x' GROUP BY c.name",
            EVERYONE,
            "ds",
        )

        (run,) = lab.runs
        assert run["engine"] == kind.upper()
        assert run["sql"].startswith(
            'SELECT c.name, COUNT(*) AS n FROM "Sales".customers AS c JOIN "staging".loads AS l '
            "ON l.customer_id = c.id WHERE c.name <> 'x' GROUP BY c.name"
        ), run["sql"]


class TestANameRegisteredInTwoSchemasIsRefusedForEveryone:
    """Both relations are registered and approved; the search path must not choose between them."""

    def _both(self, lab: Lab, kind: str) -> None:
        _source(lab, kind, ["hr", "sales"])
        lab.approve("ds", "sales", "customers")
        lab.approve("ds", "hr", "customers", fmt="VIEW")

    @EACH_SOURCE
    async def test_a_statement_of_a_caller_without_a_restriction(self, lab, kind):
        self._both(lab, kind)

        out = await lab.service(COUNT, EVERYONE, "ds")
        named = await lab.service("SELECT COUNT(*) AS count_all FROM sales.customers", EVERYONE, "ds")

        assert out.status is SqlExecutionStatus.ERROR
        assert "hr, sales" in out.reason and "schema.table" in out.reason
        assert named.status is SqlExecutionStatus.OK
        assert len(lab.runs) == 1

    @EACH_SOURCE
    async def test_a_metric_that_was_written_when_the_source_had_one_schema(self, lab, kind):
        self._both(lab, kind)

        answer = await lab.metric("SELECT * FROM customers LIMIT 3", EVERYONE, "ds")

        assert isinstance(answer, AmbiguousReferenceError), answer
        assert "hr, sales" in str(answer)
        assert lab.runs == []

    @EACH_SOURCE
    async def test_a_statement_the_model_wrote_for_a_question(self, lab, kind):
        self._both(lab, kind)

        with pytest.raises(AmbiguousReferenceError, match="hr, sales"):
            await _strategy(lab).resolve(QUESTION, NS, _context(lab.profile()))

        assert lab.runs == []

    @EACH_SOURCE
    @EACH_RESTRICTION
    async def test_a_caller_with_a_restriction(self, lab, kind, grant):
        self._both(lab, kind)

        out = await lab.service(COUNT, RESTRICTED[grant], "ds")

        assert out.status is SqlExecutionStatus.ERROR
        assert lab.runs == []


class TestWhatTheCallerIsTold:
    REASON = "Table 'customers' is registered in more than one schema of the data source (hr, sales); write it as s.t"

    def test_a_caller_who_may_see_the_source_reads_the_reason(self):
        seen = client_error_message(
            "AmbiguousReferenceError", self.REASON, SchemaVisibility(source=True, ontology=True)
        )

        assert seen == self.REASON

    @pytest.mark.parametrize("may_see_the_source", [True, False])
    def test_a_caller_with_a_restriction_is_told_how_to_ask_and_no_name(self, may_see_the_source):
        """The reason can name a table or a schema the grant does not let the caller read."""
        vis = SchemaVisibility(source=may_see_the_source, ontology=True, restricted=True)

        seen = client_error_message("AmbiguousReferenceError", self.REASON, vis)

        assert "customers" not in seen and "hr" not in seen.split() and "sales" not in seen
        assert "schema.table" in seen

    def test_a_caller_without_the_right_to_see_the_source_is_told_the_same(self):
        seen = client_error_message(
            "AmbiguousReferenceError", self.REASON, SchemaVisibility(source=False, ontology=True)
        )

        assert "customers" not in seen and "schema.table" in seen


class TestNamesThatDifferOnlyInCase:
    """Athena lower-cases every name, quoted too: two relations that differ only in case are one name there.

    On MySQL behind a federated catalog ``"ORDERS"`` returns the rows of ``orders``. So through
    Athena a name is judged as its lower-case form, a relation registered with a capital is not readable by a
    caller with a restriction, and where two schemas hold the name in either case nobody is given a guess.
    """

    @EACH_SOURCE
    async def test_in_two_schemas_they_are_refused_for_everyone(self, lab, kind):
        _source(lab, kind, ["hr", "sales"])
        lab.approve("ds", "sales", "Orders")
        lab.approve("ds", "hr", "orders")

        out = await lab.service("SELECT COUNT(*) FROM orders", EVERYONE, "ds")

        assert out.status is SqlExecutionStatus.ERROR
        assert "hr, sales" in out.reason
        assert lab.runs == []

    async def test_two_schemas_that_differ_only_in_case_are_refused_through_athena(self, lab):
        _source(lab, "federated", ["Sales", "sales"])
        lab.approve("ds", "Sales", "orders")
        lab.approve("ds", "sales", "orders")

        out = await lab.service("SELECT COUNT(*) FROM orders", EVERYONE, "ds")

        assert out.status is SqlExecutionStatus.ERROR
        assert lab.runs == []

    @pytest.mark.parametrize("grant", [{"tableAllowlist": ["orders"]}, {"columnDenylist": {"orders": ["card_no"]}}])
    async def test_twins_in_one_schema_are_judged_as_the_lower_case_one_through_athena(self, lab, grant):
        space = _source(lab, "federated", ["crm", "shop"])
        lab.approve("ds", "shop", "orders")
        lab.approve("ds", "shop", "ORDERS")
        lab.approve("ds", "crm", "customers")

        bare = await lab.service("SELECT COUNT(*) FROM orders", grant, "ds")
        capital = await lab.service('SELECT COUNT(*) FROM "ORDERS"', grant, "ds")

        assert bare.status is SqlExecutionStatus.OK, bare
        assert capital.status is SqlExecutionStatus.DENIED
        # One statement ran, and Athena was handed the schema with the name it reads in lower case.
        assert lab.reads() == [(space, "shop", "orders")], lab.runs

    @EACH_RESTRICTION
    async def test_a_relation_registered_with_a_capital_only_is_not_read_through_athena(self, lab, grant):
        _source(lab, "federated", ["crm", "shop"])
        lab.approve("ds", "shop", "CUSTOMERS")
        lab.approve("ds", "crm", "loads")
        # What Athena would read for the lower-cased name, if the engine holds it: nobody registered it.
        lab.unscanned("ds", "shop", "customers")

        out = await lab.service(COUNT, RESTRICTED[grant], "ds")

        assert out.status is SqlExecutionStatus.DENIED
        assert lab.runs == []

    @EACH_RESTRICTION
    async def test_a_schema_registered_with_a_capital_is_not_read_through_athena(self, lab, grant):
        _source(lab, "federated", ["Sales", "staging"])
        lab.approve("ds", "Sales", "customers")
        lab.approve("ds", "staging", "loads")

        out = await lab.service(COUNT, RESTRICTED[grant], "ds")

        assert out.status is SqlExecutionStatus.DENIED
        assert lab.runs == []
