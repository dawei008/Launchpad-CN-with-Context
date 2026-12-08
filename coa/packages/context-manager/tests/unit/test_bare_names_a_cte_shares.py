# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A table name written without a schema that some engine reads as a CTE of the statement.

Where a bare table name is given the schema it is registered in before the
statement is judged (``CompositeQueryExecutor.schema_named``: MySQL and SQL
Server always, PostgreSQL, Redshift and a source with a catalog of its own when
the engine would look in several schemas), the names are listed by the
firewall's rule, which is strict on purpose: ``WITH Orders AS (...) SELECT ...
FROM ORDERS`` is judged as a read of the stored ``orders``, because some engine
reads it so. SQL Server with its default collation, MySQL with
``lower_case_table_names=1``, PostgreSQL, Redshift and Athena do not: to them
``ORDERS`` is the CTE. With the schema written in front they were handed
``FROM "sales".ORDERS``, another statement, and answered from the stored table
without an error.

Such a name is given no schema and is not left to the engine either: the
statement is refused. A caller without a restriction is told how to write it
(400). A caller whose grant restricts tables or columns is refused by the
firewall, as on every other source (403), and the answer is the same whether
the name is a registered table or not. The engines' own readings are in
``tests/engines/test_names_that_differ_only_in_capitals.py``.

Real firewall, registry reader and router; toy engines (``registered_relations_lab.Lab``).
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
import sqlglot
from coa_common.metadata_store.testing import mock_metadata_store_table
from coa_serve.clients.base import ConverseResult, VectorClient, VectorHit
from coa_serve.exceptions import AccessDeniedError, AmbiguousReferenceError
from coa_serve.sql_execution import SqlExecutionStatus
from coa_serve.tier2.nl_to_sql.sql_generator import SQLGenerator
from coa_serve.tier2.nl_to_sql.strategy import NLtoSQLStrategy

from .registered_relations_lab import NS, Lab
from .test_not_a_data_query import _context

pytestmark = [pytest.mark.unit, pytest.mark.registered_relations]

EVERYONE: dict = {}
RESTRICTED = {
    "a column denylist": {"columnDenylist": {"customers": ["ssn"]}},
    "a table allowlist": {"tableAllowlist": ["orders", "customers"]},
}
EACH_CALLER = pytest.mark.parametrize("grant", ["no restriction", *sorted(RESTRICTED)])

# ``orders`` and ``customers`` are registered; the CTE is named like one of them in other capitals.
IN_OTHER_CAPITALS = {
    "declared with a capital, read in capitals": (
        "WITH Orders AS (SELECT id FROM customers) SELECT COUNT(*) AS n FROM ORDERS"
    ),
    "declared in capitals, read in lower case": (
        "WITH ORDERS AS (SELECT id FROM customers) SELECT COUNT(*) AS n FROM orders"
    ),
    "declared in lower case, read with a capital": (
        "WITH orders AS (SELECT id FROM customers) SELECT COUNT(*) AS n FROM Orders"
    ),
    "declared in quotes, read without": (
        'WITH "Orders" AS (SELECT id FROM customers) SELECT COUNT(*) AS n FROM Orders'
    ),
    "read in a subquery": (
        "WITH Orders AS (SELECT id FROM customers) SELECT id FROM customers WHERE id IN (SELECT id FROM ORDERS)"
    ),
    "read in a later CTE's body": (
        "WITH Orders AS (SELECT id FROM customers), n AS (SELECT COUNT(*) AS n FROM ORDERS) SELECT n FROM n"
    ),
    "read once as declared and once in capitals": (
        "WITH Orders AS (SELECT id FROM customers) SELECT a.id FROM Orders AS a JOIN ORDERS AS b ON b.id = a.id"
    ),
}
EACH_SPELLING = pytest.mark.parametrize("spelling", sorted(IN_OTHER_CAPITALS))

# The two other places where engines differ on whether a name is the CTE: scope, not capitals.
IN_A_BRANCH = (
    "WITH orders AS (SELECT id FROM customers) SELECT 0 AS n "
    "UNION ALL (WITH q AS (SELECT 1 AS one) SELECT COUNT(*) FROM orders)"
)
DECLARED_LATER = (
    "WITH RECURSIVE other AS (SELECT COUNT(*) AS n FROM orders), orders AS (SELECT id FROM customers) "
    "SELECT n FROM other"
)
IN_A_BRANCH_IN_OTHER_CAPITALS = (
    "WITH Orders AS (SELECT id FROM customers) SELECT 0 AS n "
    "UNION ALL (WITH q AS (SELECT 1 AS one) SELECT COUNT(*) FROM ORDERS)"
)
BY_SCOPE = {"in a branch with a WITH of its own": IN_A_BRANCH, "declared later under RECURSIVE": DECLARED_LATER}
EACH_SCOPE = pytest.mark.parametrize("scope", sorted(BY_SCOPE))

# Two CTEs of one statement whose names differ only in capitals: which one a reference reads is the engine's to say.
TWO_CTES = {
    "side by side": "WITH t AS (SELECT 1 AS n), T AS (SELECT 2 AS n) SELECT n FROM t",
    "the second in a derived table": (
        "WITH orders AS (SELECT id FROM customers) "
        "SELECT n FROM (WITH ORDERS AS (SELECT 1 AS id) SELECT COUNT(*) AS n FROM orders) AS t"
    ),
    "the second in a CTE's body": (
        "WITH orders AS (SELECT id FROM customers), "
        "x AS (WITH Orders AS (SELECT 1 AS id) SELECT COUNT(*) AS n FROM orders) SELECT n FROM x"
    ),
    "the second declared later under RECURSIVE": (
        "WITH t AS (SELECT 1 AS n) SELECT n FROM "
        "(WITH RECURSIVE a AS (SELECT n FROM t), t AS (SELECT 2 AS n) SELECT n FROM a) AS x"
    ),
}

# Where the engine looks a bare name up in one fixed place, and where it looks in several schemas.
ONE_PLACE = {"sql server": {"engine": "SQLSERVER"}, "mysql": {"engine": "MYSQL", "databaseName": "sales"}}
SEVERAL = {
    "postgresql": {"engine": "POSTGRESQL"},
    "redshift": {"engine": "REDSHIFT"},
    "athena, a catalog of its own": {"athenaDataCatalogName": "fedcat", "sourceSubType": "JDBC_DATABASE"},
}
EACH_ONE_PLACE = pytest.mark.parametrize("kind", sorted(ONE_PLACE))
EACH_SEVERAL = pytest.mark.parametrize("kind", sorted(SEVERAL))
EVERY_SOURCE = pytest.mark.parametrize("kind", sorted({**ONE_PLACE, **SEVERAL}))


@pytest.fixture
def lab(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.delenv("ATHENA_DATABASE", raising=False)
    with mock_metadata_store_table():
        yield Lab()


def _source(lab: Lab, kind: str) -> None:
    """A source of ``kind`` on which a bare name is given its schema: ``sales.orders`` and ``sales.customers``."""
    record = {**ONE_PLACE, **SEVERAL}[kind]
    schemas = ["sales"] if kind in ONE_PLACE else ["sales", "staging"]
    lab.source("ds", discoveredSchemas=schemas, **record)
    lab.approve("ds", "sales", "orders")
    lab.approve("ds", "sales", "customers")
    if kind in SEVERAL:
        lab.approve("ds", "staging", "loads")


def _grant(name: str) -> dict:
    return RESTRICTED.get(name, EVERYONE)


def _registered_nowhere(sql: str) -> str:
    """The same statement about a name the data domain registered nowhere."""
    return sql.replace("orders", "ghosts").replace("Orders", "Ghosts").replace("ORDERS", "GHOSTS")


def _refused_as_read_two_ways(kind: str) -> dict[str, str]:
    """The statements a caller without a restriction is told to write another way, on a source of ``kind``."""
    statements = dict(IN_OTHER_CAPITALS)
    if kind in SEVERAL:
        statements |= BY_SCOPE
    if kind in SEVERAL or kind == "sql server":
        statements |= {
            "in a branch with a WITH of its own": IN_A_BRANCH,
            "in a branch, in other capitals": IN_A_BRANCH_IN_OTHER_CAPITALS,
        }
    return statements


class _Writes:
    """A model that answers every question with one statement."""

    def __init__(self, sql: str) -> None:
        self._sql = sql

    async def embed(self, text: str) -> list[float]:
        return [0.1] * 16

    async def converse(self, prompt: str, **_: object) -> ConverseResult:
        return ConverseResult(text=f"```sql\n{self._sql}\n```\nConfidence: 0.9")


async def _asked(lab: Lab, sql: str, grant: dict):
    """The answer to a question whose statement the model writes as ``sql``; the refusal, when it is refused."""
    vector = AsyncMock(spec=VectorClient)
    vector.search.return_value = [
        VectorHit(
            id="c",
            text="Table: orders | Columns: id (int), customer_id (int), amount (decimal)",
            score=0.9,
            metadata={"entity_type": "class", "data_source_id": "ds"},
        )
    ]
    strategy = NLtoSQLStrategy(
        sql_generator=SQLGenerator(llm_client=_Writes(sql), vector_client=vector),  # type: ignore[arg-type]
        firewall=lab.firewall,
        query_executor=lab.router,
        oss_ontology_index="idx",
        max_shots=1,
        sources_registry=lab.sources,
    )
    try:
        return await strategy.resolve("How many orders are there?", NS, _context(lab.profile(**grant)))
    except Exception as refusal:  # noqa: BLE001  (the refusal is what is compared)
        return refusal


async def _what_the_caller_sees(lab: Lab, sql: str, grant: dict) -> dict:
    """What comes back by each way in: a statement, a metric, a question."""
    out = await lab.service(sql, grant, "ds")
    metric = await lab.metric(sql, grant, "ds")
    question = await _asked(lab, sql, grant)
    return {
        # Deep Reasoning ends the request on ``denied`` and lets the writer try again on an error.
        "a statement": (out.status, out.denied),
        "a metric": (type(metric).__name__, getattr(metric, "status_code", None), str(metric)),
        "a question": (type(question).__name__, getattr(question, "status_code", None), str(question)),
    }


NOT_ANSWERED = ("NoneType", None, "None")
ACCESS_DENIED = {
    "a statement": (SqlExecutionStatus.DENIED, True),
    "a metric": ("AccessDeniedError", 403, "Access denied"),
    "a question": ("AccessDeniedError", 403, "Access denied"),
}


def _tables_handed(lab: Lab) -> list[str]:
    """``schema.table`` (or the bare name) of every table in the statements the engines were handed."""
    dialects = {"athena": "trino", "POSTGRESQL": "postgres", "REDSHIFT": "redshift", "MYSQL": "mysql"}
    names = []
    for run in lab.runs:
        tree = sqlglot.parse_one(run["sql"], read=dialects.get(run["engine"], "tsql"))
        names += [f"{table.db}.{table.name}" if table.db else table.name for table in tree.find_all(sqlglot.exp.Table)]
    return names


class TestANameThatIsACteSInOtherCapitals:
    @EVERY_SOURCE
    @EACH_SPELLING
    async def test_is_given_no_schema_and_the_statement_is_not_run(self, lab, kind, spelling):
        _source(lab, kind)
        sql = IN_OTHER_CAPITALS[spelling]

        with pytest.raises(AmbiguousReferenceError) as refused:
            await lab.router.schema_named(sql, namespace=NS, data_source_id="ds")
        out = await lab.service(sql, EVERYONE, "ds")
        answer = await lab.metric(sql, EVERYONE, "ds")

        assert lab.runs == []
        assert out.status is SqlExecutionStatus.ERROR
        assert isinstance(answer, AmbiguousReferenceError)
        reason = str(refused.value)
        assert "some database engines read as a common table expression and others as a stored table" in reason
        assert "spell it exactly as the WITH clause does" in reason
        assert "To read the stored table, write it as schema.table" in reason
        assert reason in out.reason

    @EVERY_SOURCE
    @pytest.mark.parametrize("grant", sorted(RESTRICTED))
    async def test_a_restricted_caller_s_statement_is_not_run_either(self, lab, kind, grant):
        _source(lab, kind)

        for sql in IN_OTHER_CAPITALS.values():
            out = await lab.service(sql, RESTRICTED[grant], "ds")
            answer = await lab.metric(sql, RESTRICTED[grant], "ds")

            assert out.status is SqlExecutionStatus.DENIED, sql
            assert isinstance(answer, AccessDeniedError), sql
        assert lab.runs == []

    @EVERY_SOURCE
    @EACH_CALLER
    async def test_spelled_as_the_with_clause_spells_it_the_cte_is_read(self, lab, kind, grant):
        _source(lab, kind)

        out = await lab.service(
            "WITH Orders AS (SELECT id FROM customers) SELECT COUNT(*) AS n FROM Orders", _grant(grant), "ds"
        )

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert lab.reads() == [(lab._key("ds", "sales", "customers"))]
        assert "sales.orders" not in [name.lower() for name in _tables_handed(lab)]

    @EVERY_SOURCE
    async def test_written_with_its_schema_the_stored_table_is_read(self, lab, kind):
        _source(lab, kind)

        out = await lab.service(
            "WITH Orders AS (SELECT id FROM customers) SELECT COUNT(*) AS n FROM sales.orders", EVERYONE, "ds"
        )

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert sorted(lab.reads()) == [lab._key("ds", "sales", "customers"), lab._key("ds", "sales", "orders")]

    @EACH_ONE_PLACE
    async def test_a_name_registered_nowhere_goes_on_as_written_where_the_engine_looks_in_one_place(self, lab, kind):
        """Like any other name that is not registered there: the engine reads its CTE, or finds no such table."""
        _source(lab, kind)
        written = "WITH Paid AS (SELECT id FROM sales.orders) SELECT COUNT(*) AS n FROM PAID"

        assert await lab.router.schema_named(written, namespace=NS, data_source_id="ds") == written
        out = await lab.service(written, EVERYONE, "ds")

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert "PAID" in _tables_handed(lab)

    @EACH_SEVERAL
    async def test_a_name_registered_nowhere_is_told_how_to_spell_it_where_the_engine_looks_in_several(self, lab, kind):
        """It was refused there before, told to name a schema: ``PAID`` is no stored table to write so."""
        _source(lab, kind)

        with pytest.raises(AmbiguousReferenceError, match="spell it exactly as the WITH clause does"):
            await lab.router.schema_named(
                "WITH Paid AS (SELECT id FROM sales.orders) SELECT COUNT(*) AS n FROM PAID",
                namespace=NS,
                data_source_id="ds",
            )


# A grant may list the table the name is like, or not; a column restriction lists no table.
EVERY_RESTRICTION = {
    "a column denylist": {"columnDenylist": {"customers": ["ssn"]}},
    "a table allowlist with the table": {"tableAllowlist": ["orders", "customers"]},
    "a table allowlist without it": {"tableAllowlist": ["customers"]},
}


class TestARestrictedCallerIsToldNothingOfTheRegistry:
    """Whether a name is a registered table is not for a caller to learn whose grant may leave that table out.

    Refused by the step that gives names their schema, such a statement would
    be answered 400 where the name is registered and 403 where it is not. So
    for such a caller the step reads no registry: the statement goes to the
    firewall as asked, and the firewall's answer to a bare name that is read two
    ways is an access denial on every source.
    """

    @EVERY_SOURCE
    @pytest.mark.parametrize("grant", sorted(EVERY_RESTRICTION))
    async def test_the_answer_is_the_same_for_a_registered_name_and_for_one_registered_nowhere(self, lab, kind, grant):
        _source(lab, kind)

        for shape, sql in _refused_as_read_two_ways(kind).items():
            # What this is about: the statements a caller without a restriction is told to write another way.
            told = await lab.service(sql, EVERYONE, "ds")
            assert told.status is SqlExecutionStatus.ERROR and "common table expression" in told.reason, shape

            registered = await _what_the_caller_sees(lab, sql, EVERY_RESTRICTION[grant])
            nowhere = await _what_the_caller_sees(lab, _registered_nowhere(sql), EVERY_RESTRICTION[grant])

            assert nowhere == registered, shape
            # A name in double quotes is no statement the question path reads for MySQL or SQL Server: no answer.
            assert registered in (ACCESS_DENIED, ACCESS_DENIED | {"a question": NOT_ANSWERED}), shape
        assert lab.runs == []

    @EVERY_SOURCE
    async def test_the_registry_is_not_read_for_such_a_statement(self, lab, kind, monkeypatch):
        _source(lab, kind)
        read = AsyncMock(side_effect=AssertionError("the registry was read"))
        monkeypatch.setattr(lab.catalog, "relations", read)

        for sql in _refused_as_read_two_ways(kind).values():
            assert await lab.router.schema_named(sql, namespace=NS, data_source_id="ds", restricted=True) == sql
        read.assert_not_awaited()

    @EACH_ONE_PLACE
    @pytest.mark.parametrize("grant", sorted(EVERY_RESTRICTION))
    async def test_a_statement_without_such_a_name_is_given_its_schema_as_before(self, lab, kind, grant):
        _source(lab, kind)

        out = await lab.service("SELECT COUNT(*) AS n FROM customers", EVERY_RESTRICTION[grant], "ds")

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert out.authorized_sql == 'SELECT COUNT(*) AS n FROM "sales".customers'


class TestTwoCtesWhoseNamesDifferOnlyInCapitals:
    """Both are CTEs to every engine, and the engines differ on which of the two a reference reads.

    A restricted caller's CTEs are each written under a name of its own, each
    reference with the CTE the strict rule binds it to. Where the engine would
    bind the reference to the other CTE, that is another statement, with
    another answer (PostgreSQL 17 and MySQL with ``lower_case_table_names=1``
    read the inner ``ORDERS``: 1; renamed, they are handed the outer one: 2).
    Nothing stored is read either way, so this is no access question: the
    statement is not written for such a caller.
    """

    @EVERY_SOURCE
    @pytest.mark.parametrize("grant", sorted(EVERY_RESTRICTION))
    @pytest.mark.parametrize("shape", sorted(TWO_CTES))
    async def test_a_restricted_caller_is_refused(self, lab, kind, grant, shape):
        _source(lab, kind)

        seen = await _what_the_caller_sees(lab, TWO_CTES[shape], EVERY_RESTRICTION[grant])

        assert seen == ACCESS_DENIED
        assert lab.runs == []

    @pytest.mark.parametrize("shape", sorted(TWO_CTES))
    async def test_the_refusal_says_to_give_each_a_name_of_its_own(self, lab, shape):
        """The reason is the firewall's, kept in the log and the trace; the caller is told "Access denied"."""
        _source(lab, "sql server")

        out = await lab.service(TWO_CTES[shape], EVERY_RESTRICTION["a table allowlist with the table"], "ds")

        assert out.status is SqlExecutionStatus.DENIED
        assert "more than one common table expression" in out.reason
        assert "give each of them a name of its own" in out.reason

    @EVERY_SOURCE
    @pytest.mark.parametrize("shape", sorted(TWO_CTES))
    async def test_a_caller_without_a_restriction_is_left_to_the_engine_as_asked(self, lab, kind, shape):
        """Not renamed, so the engine reads its own way: an error where it takes the two for one name."""
        _source(lab, kind)
        sql = TWO_CTES[shape]

        assert await lab.router.schema_named(sql, namespace=NS, data_source_id="ds") in (
            sql,
            sql.replace("FROM customers", 'FROM "sales".customers'),
        )

    @EVERY_SOURCE
    @pytest.mark.parametrize("grant", sorted(RESTRICTED))
    async def test_a_cte_that_hides_one_of_the_same_spelling_is_read_by_every_engine_alike(self, lab, kind, grant):
        _source(lab, kind)
        hidden = (
            "WITH recent AS (SELECT id FROM customers) "
            "SELECT n FROM (WITH recent AS (SELECT 1 AS id) SELECT COUNT(*) AS n FROM recent) AS t"
        )

        out = await lab.service(hidden, RESTRICTED[grant], "ds")

        assert out.status is SqlExecutionStatus.OK, out.reason


class TestWhatIsJudgedIsWhatRuns:
    """A statement that goes on is judged as the text it runs as; a refused one reaches no engine."""

    @EVERY_SOURCE
    @pytest.mark.parametrize("grant", sorted(RESTRICTED))
    async def test_the_text_the_firewall_judged_is_the_text_the_router_is_handed(self, lab, kind, grant, monkeypatch):
        _source(lab, kind)
        allowed: list[str] = []
        denied: list[str] = []
        handed: list[str] = []
        evaluate, execute = lab.firewall.evaluate, lab.router.execute

        def recording_evaluate(sql, *args, **kwargs):
            result = evaluate(sql, *args, **kwargs)
            (denied if result.denied else allowed).append(sql)
            return result

        async def recording_execute(sql, **kwargs):
            handed.append(sql)
            return await execute(sql, **kwargs)

        monkeypatch.setattr(lab.firewall, "evaluate", recording_evaluate)
        monkeypatch.setattr(lab.router, "execute", recording_execute)
        as_declared = "WITH Orders AS (SELECT id FROM customers) SELECT COUNT(*) AS n FROM Orders"

        out = await lab.service(as_declared, RESTRICTED[grant], "ds")
        await lab.metric(as_declared, RESTRICTED[grant], "ds")
        for sql in IN_OTHER_CAPITALS.values():
            await lab.service(sql, RESTRICTED[grant], "ds")
            await lab.metric(sql, RESTRICTED[grant], "ds")

        assert out.status is SqlExecutionStatus.OK, out.reason
        # What the firewall allowed is what the router was handed, text for text.
        assert allowed == ['WITH Orders AS (SELECT id FROM "sales".customers) SELECT COUNT(*) AS n FROM Orders'] * 2
        assert handed == allowed
        # The others were judged as they were asked, each refused, and none reached the router.
        assert sorted(denied) == sorted([*IN_OTHER_CAPITALS.values()] * 2)


class TestANameThatIsACteByAnotherScope:
    """A CTE declared later under ``WITH RECURSIVE``, or outside a branch that has a ``WITH`` of its own."""

    @EACH_SEVERAL
    @EACH_SCOPE
    async def test_is_refused_where_the_engine_reads_the_cte(self, lab, kind, scope):
        """PostgreSQL reads the CTE in both places; Redshift and Athena were not run and are held to the same."""
        _source(lab, kind)

        out = await lab.service(BY_SCOPE[scope], EVERYONE, "ds")
        answer = await lab.metric(BY_SCOPE[scope], EVERYONE, "ds")

        assert lab.runs == []
        assert out.status is SqlExecutionStatus.ERROR
        assert "some database engines read as a common table expression" in out.reason
        assert isinstance(answer, AmbiguousReferenceError)

    @pytest.mark.parametrize("sql", [IN_A_BRANCH, IN_A_BRANCH_IN_OTHER_CAPITALS], ids=["as declared", "other capitals"])
    async def test_sql_server_is_handed_a_branch_s_with_at_the_top_so_the_name_in_the_branch_is_refused(self, lab, sql):
        """T-SQL has no ``WITH`` inside a query: its writer moves the branch's to the top, where the CTE is in sight.

        With ``[sales]`` in front the stored ``orders`` was counted (4) where the
        statement the engine can run counts the CTE (2).
        """
        _source(lab, "sql server")

        with pytest.raises(AmbiguousReferenceError) as refused:
            await lab.router.schema_named(sql, namespace=NS, data_source_id="ds")
        out = await lab.service(sql, EVERYONE, "ds")
        answer = await lab.metric(sql, EVERYONE, "ds")

        assert lab.runs == []
        assert out.status is SqlExecutionStatus.ERROR
        assert isinstance(answer, AmbiguousReferenceError)
        assert "some database engines read as a common table expression and others as a stored table" in str(
            refused.value
        )
        assert "branch" in str(refused.value)

    @pytest.mark.parametrize(
        ("kind", "sql"),
        [("mysql", IN_A_BRANCH), ("mysql", IN_A_BRANCH_IN_OTHER_CAPITALS), ("mysql", DECLARED_LATER)]
        + [("sql server", DECLARED_LATER)],
        ids=["mysql, a branch", "mysql, a branch in other capitals", "mysql, declared later", "sql server, later"],
    )
    async def test_is_given_its_schema_where_the_engine_reads_the_stored_table(self, lab, kind, sql):
        """MySQL 8.4 reads the stored table in both places, SQL Server 2019 before the declaration."""
        _source(lab, kind)

        named = await lab.router.schema_named(sql, namespace=NS, data_source_id="ds")

        stored = {
            f"{table.db}.{table.name}".lower()
            for table in sqlglot.parse_one(named, read="trino").find_all(sqlglot.exp.Table)
            if table.name.lower() in ("orders", "customers") and table.db
        }
        assert stored == {"sales.orders", "sales.customers"}


class TestWhereNoSchemaIsGiven:
    """A source with one schema, and a Glue database: the statement goes on as written.

    PostgreSQL and Redshift fold the two names to one and Athena compares names
    without case, so the engine reads the CTE.
    """

    @pytest.mark.parametrize("engine", ["POSTGRESQL", "REDSHIFT"])
    @EACH_SPELLING
    async def test_an_engine_with_one_schema_on_its_search_path(self, lab, engine, spelling):
        lab.source("ds", engine=engine, discoveredSchemas=["sales"])
        lab.approve("ds", "sales", "orders")
        lab.approve("ds", "sales", "customers")
        sql = IN_OTHER_CAPITALS[spelling]

        assert await lab.router.schema_named(sql, namespace=NS, data_source_id="ds") == sql
        out = await lab.service(sql, EVERYONE, "ds")

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert [name for name in _tables_handed(lab) if "." in name] == []

    @EACH_SPELLING
    async def test_a_glue_database(self, lab, spelling):
        lab.source("ds", athenaDatabase="sales")
        lab.approve("ds", "sales", "orders")
        lab.approve("ds", "sales", "customers")
        sql = IN_OTHER_CAPITALS[spelling]

        assert await lab.router.schema_named(sql, namespace=NS, data_source_id="ds") == sql
        out = await lab.service(sql, EVERYONE, "ds")

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert [name for name in _tables_handed(lab) if "." in name] == []
