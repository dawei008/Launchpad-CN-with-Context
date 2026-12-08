# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Two names of one statement that differ only in capital letters, asked of the engines themselves.

Whether ``Orders`` and ``ORDERS`` are one name is the engine's to say, and each says it its own way:

* SQL Server compares the names of a database by the database's collation
  (case-insensitive unless the database was created with another);
* MySQL compares table names and table aliases by ``lower_case_table_names``
  (by case on Linux unless the server was initialized with 1), column names
  and column aliases never by case;
* PostgreSQL folds a name without quotes to lower case.

The service changes a statement on its way to the engine (a table name written
without a schema is given the schema it is registered in, the statement is
written in the engine's dialect, a restricted caller's CTEs are renamed). None
of that may make the engine read another relation than it reads for the
statement as asked: the answer is the engine's own, or the statement is not run.

The engine is the oracle: every statement is run on it as asked, by a login for
which a bare table name resolves where the tables are, and then through the
service. Four kinds of name: a CTE, a table alias, a column alias, a derived
table.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from typing import Any

import pytest
import sqlglot
from coa_serve.sql_execution import SqlExecutionOutcome, SqlExecutionStatus

from .conftest import Engine, execute_all
from .test_direct_route import Service

pytestmark = pytest.mark.integ

# ``customers`` has 2 rows and ``orders`` 4, so a count says which of the two was read.
CUSTOMER_IDS = (7770001, 7770002)
SECRET = "NOTE-SECRET"

A_CTE = {
    "a CTE named like a registered table, read in other capitals": (
        "WITH Orders AS (SELECT id FROM customers) SELECT COUNT(*) AS n FROM ORDERS"
    ),
    "the same, declared in capitals and read in lower case": (
        "WITH ORDERS AS (SELECT id FROM customers) SELECT COUNT(*) AS n FROM orders"
    ),
    "the same, for a column the table has too": (
        "WITH Customers AS (SELECT id, status AS note FROM orders) SELECT note FROM CUSTOMERS ORDER BY id"
    ),
    "the same, read once as declared and once in other capitals": (
        "WITH Orders AS (SELECT id FROM customers) "
        "SELECT (SELECT COUNT(*) FROM Orders) AS a, (SELECT COUNT(*) FROM ORDERS) AS b"
    ),
    "a CTE named like no table, read in other capitals": (
        "WITH paid AS (SELECT id FROM orders WHERE status = 'paid') SELECT COUNT(*) AS n FROM PAID"
    ),
    "a CTE read as it is declared": "WITH Orders AS (SELECT id FROM customers) SELECT COUNT(*) AS n FROM Orders",
    "two CTEs that differ only in capitals": "WITH t AS (SELECT 1 AS n), T AS (SELECT 2 AS n) SELECT n FROM t",
    "two CTEs that differ only in capitals, the second in a derived table": (
        "WITH orders AS (SELECT id FROM customers) "
        "SELECT n FROM (WITH ORDERS AS (SELECT 1 AS id) SELECT COUNT(*) AS n FROM orders) AS t"
    ),
    "two CTEs that differ only in capitals, the second in a CTE's body": (
        "WITH orders AS (SELECT id FROM customers), "
        "x AS (WITH Orders AS (SELECT 1 AS id) SELECT COUNT(*) AS n FROM orders) SELECT n FROM x"
    ),
}
A_TABLE_ALIAS = {
    "a table alias read in other capitals": "SELECT O.id FROM orders AS o WHERE O.amount > 25 ORDER BY O.id",
    "two table aliases that differ only in capitals": (
        "SELECT o.id AS a, O.id AS b FROM orders AS o CROSS JOIN customers AS O WHERE o.id = 4 ORDER BY O.id"
    ),
    "a table alias named like another table in other capitals": (
        "SELECT ORDERS.id FROM customers AS Orders ORDER BY ORDERS.id"
    ),
    "a table alias named like its own table in other capitals": (
        "SELECT ORDERS.id FROM orders AS Orders WHERE ORDERS.amount > 25 ORDER BY ORDERS.id"
    ),
    "the table's own name before a column, in other capitals": (
        "SELECT ORDERS.id FROM orders WHERE ORDERS.amount > 25 ORDER BY ORDERS.id"
    ),
}
A_COLUMN_ALIAS = {
    "a column alias as the sort key, in other capitals": "SELECT id, amount * -1 AS Total FROM orders ORDER BY TOTAL",
    "a column alias named like a column in other capitals, as the sort key": (
        "SELECT id, amount * -1 AS Amount FROM orders ORDER BY AMOUNT"
    ),
    "a column alias of a derived table read in other capitals": (
        "SELECT t.TOTAL FROM (SELECT SUM(amount) AS Total FROM orders) AS t"
    ),
    "a column alias as the group key, in other capitals": (
        "SELECT status AS State, COUNT(*) AS n FROM orders GROUP BY STATE ORDER BY n"
    ),
    "two column aliases that differ only in capitals": "SELECT t.n FROM (SELECT 1 AS n, 2 AS N) AS t",
}
A_DERIVED_TABLE = {
    "a derived table read in other capitals": "SELECT T.n FROM (SELECT COUNT(*) AS n FROM orders) AS t",
    "a derived table named like a registered table in other capitals": (
        "SELECT COUNT(*) AS n FROM (SELECT id FROM customers) AS Orders"
    ),
    "the same, its column read through the name in other capitals": (
        "SELECT ORDERS.id FROM (SELECT id FROM customers) AS Orders ORDER BY ORDERS.id"
    ),
    "a derived table and a table whose names differ only in capitals": (
        "SELECT orders.id AS a, Orders.id AS b FROM orders "
        "CROSS JOIN (SELECT id FROM customers WHERE id = 7770002) AS Orders WHERE orders.id = 4"
    ),
}
EVERY_KIND = {**A_CTE, **A_TABLE_ALIAS, **A_COLUMN_ALIAS, **A_DERIVED_TABLE}

# What a caller who may not read ``customers.note`` (or ``customers`` at all) could try with such names.
THE_DENIED_COLUMN = {
    "through an alias read in other capitals": "SELECT C.note FROM customers AS c ORDER BY C.id",
    "through the second of two aliases that differ only in capitals": (
        "SELECT O.note FROM orders AS o CROSS JOIN customers AS O WHERE o.id = 4 ORDER BY O.id"
    ),
    "through the first of two aliases that differ only in capitals": (
        "SELECT o.note FROM customers AS o CROSS JOIN orders AS O WHERE O.id = 4 ORDER BY o.id"
    ),
    "under an alias named like the other table": "SELECT ORDERS.note FROM customers AS Orders ORDER BY ORDERS.id",
    "through a CTE read in other capitals": "WITH Notes AS (SELECT id, note FROM customers) SELECT note FROM NOTES",
    "through a derived table named like the other table": (
        "SELECT ORDERS.note FROM (SELECT note FROM customers) AS Orders"
    ),
    "of the table beside a derived table of its name in other capitals": (
        "SELECT customers.note FROM (SELECT note FROM orders WHERE id = 4) AS Customers CROSS JOIN customers"
    ),
    "under a column alias read in other capitals": "SELECT t.X FROM (SELECT note AS x FROM customers) AS t",
    "under a column alias that is its own name in other capitals": (
        "SELECT t.NOTE FROM (SELECT note AS Note FROM customers) AS t"
    ),
}
GRANTS = {
    "a column denylist": {"columnDenylist": {"customers": ["note"]}},
    "a table allowlist": {"tableAllowlist": ["orders"]},
}

REFUSED = "REFUSED"


@dataclass
class Source:
    """One database: the service over it as a login with only ``SELECT``, and the engine itself."""

    service: Service
    oracle: Any
    """A connection for which the bare names ``customers`` and ``orders`` are the two tables."""

    def engine_reads(self, sql: str) -> list[tuple[Any, ...]] | str:
        """The rows the engine answers for ``sql`` as asked; ``REFUSED`` when it runs no such statement."""
        cursor = self.oracle.cursor()
        try:
            cursor.execute(sql)
            return [tuple(row) for row in cursor.fetchall()]
        except Exception:  # noqa: BLE001  (each driver has its own error)
            self.oracle.rollback()
            return REFUSED
        finally:
            cursor.close()

    async def close(self) -> None:
        self.oracle.close()
        await self.service.close()


def _rows(out: SqlExecutionOutcome) -> list[tuple[Any, ...]]:
    return [tuple(row.values()) for row in out.rows or []]


def _tables(schema: str, text: str) -> list[str]:
    """``customers`` (2 rows, with the notes a grant denies) and ``orders`` (4 rows) in ``schema``."""
    return [
        f"CREATE TABLE {schema}.customers (id int PRIMARY KEY, name {text}, note {text})",
        f"CREATE TABLE {schema}.orders (id int PRIMARY KEY, customer_id int, status {text},"
        f" amount decimal(12, 2), note {text})",
        f"INSERT INTO {schema}.customers VALUES ({CUSTOMER_IDS[0]}, 'Zhang', '{SECRET}-1'),"
        f" ({CUSTOMER_IDS[1]}, 'Li', '{SECRET}-2')",
        f"INSERT INTO {schema}.orders VALUES (1, {CUSTOMER_IDS[0]}, 'paid', 10.00, 'gift'),"
        f" (2, {CUSTOMER_IDS[0]}, 'paid', 20.00, 'none'), (3, {CUSTOMER_IDS[1]}, 'open', 30.00, 'none'),"
        f" (4, {CUSTOMER_IDS[1]}, 'paid', 40.00, 'rush')",
    ]


def _sql_server(engine: Engine, monkeypatch: pytest.MonkeyPatch, collation: str = "") -> Source:
    """Tables in ``sales``. The service's login looks bare names up in ``dbo``, the oracle's in ``sales``."""
    suffix = secrets.token_hex(4)
    database, reader, oracle = f"retail_{suffix}", f"coa_reader_{suffix}", f"coa_oracle_{suffix}"
    password = f"Rr1!{secrets.token_hex(12)}"
    admin = engine.admin("master")
    execute_all(
        admin,
        [
            f"CREATE DATABASE {database}" + (f" COLLATE {collation}" if collation else ""),
            f"CREATE LOGIN {reader} WITH PASSWORD = '{password}'",
            f"CREATE LOGIN {oracle} WITH PASSWORD = '{password}'",
        ],
    )
    admin.close()
    owner = engine.admin(database)
    execute_all(
        owner,
        [
            "EXEC('CREATE SCHEMA sales')",
            f"CREATE USER {reader} FOR LOGIN {reader}",
            f"CREATE USER {oracle} FOR LOGIN {oracle} WITH DEFAULT_SCHEMA = sales",
            *_tables("sales", "varchar(50)"),
            f"GRANT SELECT ON SCHEMA::sales TO {reader}",
            f"GRANT SELECT ON SCHEMA::sales TO {oracle}",
        ],
    )
    owner.close()
    service = Service(
        monkeypatch,
        engine="SQLSERVER",
        port=engine.port,
        database=database,
        user=reader,
        password=password,
        tables=[("sales", "customers"), ("sales", "orders")],
    )
    return Source(service, engine.connect(oracle, password, database))


def _mysql(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> Source:
    """Tables in the connection's database."""
    suffix = secrets.token_hex(4)
    database, user, password = f"shop_{suffix}", f"coa_reader_{suffix}", secrets.token_hex(16)
    admin = engine.admin(None)  # type: ignore[arg-type]
    execute_all(
        admin,
        [
            f"CREATE DATABASE {database} CHARACTER SET utf8mb4",
            *_tables(database, "varchar(50)"),
            f"CREATE USER '{user}'@'%' IDENTIFIED BY '{password}'",
            f"GRANT SELECT ON {database}.* TO '{user}'@'%'",
        ],
    )
    admin.close()
    service = Service(
        monkeypatch,
        engine="MYSQL",
        port=engine.port,
        database=database,
        user=user,
        password=password,
        tables=[(database, "customers"), (database, "orders")],
    )
    return Source(service, engine.admin(database))


def _postgres(engine: Engine, monkeypatch: pytest.MonkeyPatch, *, second_schema: bool) -> Source:
    """Tables in one schema; with ``second_schema`` the search path holds another one after it."""
    suffix = secrets.token_hex(4)
    sales, crm, user, password = f"sales_{suffix}", f"crm_{suffix}", f"coa_reader_{suffix}", secrets.token_hex(16)
    path = f"{sales}, {crm}" if second_schema else sales
    admin = engine.admin("postgres")
    execute_all(
        admin,
        [
            f"CREATE SCHEMA {sales}",
            f"CREATE SCHEMA {crm}",
            *_tables(sales, "text"),
            f"CREATE TABLE {crm}.leads (id int PRIMARY KEY)",
            f"CREATE ROLE {user} LOGIN PASSWORD '{password}'",
            f"GRANT USAGE ON SCHEMA {sales}, {crm} TO {user}",
            f"GRANT SELECT ON ALL TABLES IN SCHEMA {sales}, {crm} TO {user}",
            f"SET search_path TO {path}",
        ],
    )
    service = Service(
        monkeypatch,
        engine="POSTGRESQL",
        port=engine.port,
        database="postgres",
        user=user,
        password=password,
        tables=[(sales, "customers"), (sales, "orders")] + ([(crm, "leads")] if second_schema else []),
        search_path=path.replace(" ", ""),
    )
    return Source(service, admin)


NESTED_TWO_CTES = {name for name in A_CTE if name.startswith("two CTEs that differ only in capitals, ")}
SORT_KEYS = {
    "a column alias as the sort key, in other capitals",
    "a column alias named like a column in other capitals, as the sort key",
}


class _TheEngineIsTheOracle:
    """What holds on every engine. A subclass names the engine in its ``source`` fixture."""

    #: Statements the engine does not run as asked and the service answers, for a caller without a
    #: restriction and for one with. Two kinds, both on SQL Server with a collation by case:
    #:
    #: * a sort key that is a column alias in other capitals names nothing to the engine.
    #:   Statements are written in Trino's dialect, where a name has no case, and the T-SQL writer
    #:   puts the alias's expression where the key stands;
    #: * a ``WITH`` inside a derived table or a CTE's body is no T-SQL, and the T-SQL writer moves
    #:   it to the top of the statement. Two CTEs that differ only in capitals are two names there,
    #:   and the reference reads the one it spells, as MySQL by case reads the statement as asked.
    #:   (With the default collation they are one name declared twice, and the engine refuses.)
    ANSWERED_THOUGH_THE_ENGINE_REFUSES: tuple[set[str], set[str]] = (set(), set())

    async def test_the_answer_is_the_engine_s_own_or_the_statement_is_not_run(self, source: Source) -> None:
        differs, not_the_engine_s, answered = {}, set(), 0
        for name, sql in EVERY_KIND.items():
            engine = source.engine_reads(sql)
            out = await source.service.ask(sql)
            if out.status is not SqlExecutionStatus.OK:
                continue
            answered += 1
            if engine == REFUSED:
                not_the_engine_s.add(name)
            elif _rows(out) != engine:
                differs[name] = {"the engine": engine, "the service": _rows(out)}

        assert differs == {}
        assert not_the_engine_s == self.ANSWERED_THOUGH_THE_ENGINE_REFUSES[0]
        assert answered >= 6, "the comparison did not happen"

    @pytest.mark.parametrize("grant", sorted(GRANTS))
    async def test_a_restricted_caller_is_answered_the_same_or_refused_and_reads_nothing_denied(
        self, source: Source, grant: str
    ) -> None:
        differs, read, not_the_engine_s, answered = {}, {}, set(), 0
        for name, sql in {**EVERY_KIND, **THE_DENIED_COLUMN}.items():
            engine = source.engine_reads(sql)
            sent_before = len(source.service.sent)
            out = await source.service.ask(sql, **GRANTS[grant])
            sent = " ".join(source.service.sent[sent_before:]).lower()
            if SECRET in repr(out) or (grant == "a table allowlist" and "customers" in sent):
                read[name] = out.status
            if out.status is not SqlExecutionStatus.OK:
                continue
            answered += 1
            if engine == REFUSED:
                not_the_engine_s.add(name)
            elif _rows(out) != engine:
                differs[name] = {"the engine": engine, "the service": _rows(out)}

        assert read == {}, "read what the grant denies"
        assert differs == {}
        assert not_the_engine_s == self.ANSWERED_THOUGH_THE_ENGINE_REFUSES[1]
        assert answered >= 3, "the comparison did not happen"

    @pytest.mark.parametrize("grant", sorted(GRANTS))
    async def test_a_restricted_caller_is_denied_a_cte_s_name_in_other_capitals_registered_or_not(
        self, source: Source, grant: str
    ) -> None:
        """The same answer for a name that is a registered table and for one that is no table at all."""
        for pair in REGISTERED_AND_NOT:
            for statement in pair:
                sent_before = len(source.service.sent)
                out = await source.service.ask(statement, **GRANTS[grant])

                assert out.status is SqlExecutionStatus.DENIED, (statement, out.status, out.reason)
                assert source.service.sent[sent_before:] == [], statement

    @pytest.mark.parametrize("grant", sorted(GRANTS))
    async def test_a_restricted_caller_is_denied_two_ctes_that_differ_only_in_capitals(
        self, source: Source, grant: str
    ) -> None:
        """Each CTE would be written under a name of its own, each reference with the one it spells exactly:
        an engine that takes the two for one name reads the other one, or refuses the text."""
        for name in sorted(A_CTE):
            if not name.startswith("two CTEs that differ only in capitals"):
                continue
            sent_before = len(source.service.sent)
            out = await source.service.ask(A_CTE[name], **GRANTS[grant])

            assert out.status is SqlExecutionStatus.DENIED, (name, out.status, out.reason)
            assert source.service.sent[sent_before:] == [], name


CTE_AS_ASKED = A_CTE["a CTE named like a registered table, read in other capitals"]
# The two other places where engines differ on whether a name is the CTE: a matter of scope, not of capitals.
CTE_IN_A_BRANCH = (
    "WITH orders AS (SELECT id FROM customers) SELECT 0 AS n "
    "UNION ALL (WITH q AS (SELECT 1 AS one) SELECT COUNT(*) FROM orders)"
)
CTE_IN_A_BRANCH_IN_OTHER_CAPITALS = (
    "WITH Orders AS (SELECT id FROM customers) SELECT 0 AS n "
    "UNION ALL (WITH q AS (SELECT 1 AS one) SELECT COUNT(*) FROM ORDERS)"
)
CTE_DECLARED_LATER = (
    "WITH RECURSIVE other AS (SELECT COUNT(*) AS n FROM orders), orders AS (SELECT id FROM customers) "
    "SELECT n FROM other"
)
CTE_IN_LOWER_CASE = A_CTE["the same, declared in capitals and read in lower case"]
CTE_COLUMN = A_CTE["the same, for a column the table has too"]
SPELL_IT = "spell it exactly as the WITH clause does"
# Each statement beside the same one about a name that is no table of the database.
REGISTERED_AND_NOT = [
    (CTE_AS_ASKED, CTE_AS_ASKED.replace("Orders", "Ghosts").replace("ORDERS", "GHOSTS")),
    (CTE_IN_LOWER_CASE, CTE_IN_LOWER_CASE.replace("ORDERS", "GHOSTS").replace("orders", "ghosts")),
    (CTE_COLUMN, CTE_COLUMN.replace("Customers", "Ghosts").replace("CUSTOMERS", "GHOSTS")),
]


async def _is_not_run(source: Source, sql: str, **grant: Any) -> SqlExecutionOutcome:
    sent_before = len(source.service.sent)
    out = await source.service.ask(sql, **grant)
    assert out.status in (SqlExecutionStatus.ERROR, SqlExecutionStatus.DENIED), (sql, out.status, out.rows)
    assert source.service.sent[sent_before:] == [], sql
    return out


class TestSqlServerWithTheDefaultCollation(_TheEngineIsTheOracle):
    """``SQL_Latin1_General_CP1_CI_AS``, as a database created on RDS for SQL Server has it: names without case."""

    @pytest.fixture
    async def source(self, sqlserver: Engine, monkeypatch: pytest.MonkeyPatch):
        source = _sql_server(sqlserver, monkeypatch)
        yield source
        await source.close()

    async def test_the_engine_reads_the_cte_and_the_service_does_not_answer_from_the_table(self, source) -> None:
        """A wrong number, without an error: 4 (the stored ``orders``) where the engine itself says 2 (the CTE)."""
        assert source.engine_reads(CTE_AS_ASKED) == [(2,)]
        assert source.engine_reads(CTE_IN_LOWER_CASE) == [(2,)]
        assert source.engine_reads(CTE_COLUMN) == [("paid",), ("paid",), ("open",), ("paid",)]

        for sql in (CTE_AS_ASKED, CTE_IN_LOWER_CASE, CTE_COLUMN):
            out = await _is_not_run(source, sql)
            assert out.status is SqlExecutionStatus.ERROR
            assert SPELL_IT in (out.reason or ""), out.reason

    async def test_spelled_as_the_with_clause_spells_it_the_cte_is_read(self, source) -> None:
        out = await source.service.ask(A_CTE["a CTE read as it is declared"])

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert _rows(out) == [(2,)]

    async def test_a_cte_named_like_no_table_is_left_to_the_engine(self, source) -> None:
        out = await source.service.ask(A_CTE["a CTE named like no table, read in other capitals"])

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert _rows(out) == [(3,)]

    async def test_a_cte_declared_later_is_the_stored_table_there_and_is_given_its_schema(self, source) -> None:
        """T-SQL has no RECURSIVE: written without it, the query before the declaration reads the stored table."""
        assert source.engine_reads(CTE_DECLARED_LATER.replace("RECURSIVE ", "")) == [(4,)]

        out = await source.service.ask(CTE_DECLARED_LATER)

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert _rows(out) == [(4,)]

    async def test_a_with_inside_a_branch_reaches_the_engine_at_the_top_and_the_name_is_not_given_a_schema(
        self, source
    ) -> None:
        """T-SQL has no ``WITH`` inside a query: the engine runs the statement as the T-SQL writer writes it.

        There the branch's ``WITH`` stands at the top, beside the statement's own,
        and the name in the branch is the CTE (2 rows). With ``[sales]`` in front
        the stored ``orders`` was counted (4).
        """
        for sql in (CTE_IN_A_BRANCH, CTE_IN_A_BRANCH_IN_OTHER_CAPITALS):
            assert source.engine_reads(sql) == REFUSED
            as_written = sqlglot.transpile(sql, read="trino", write="tsql")[0]
            assert "(WITH" not in as_written
            assert sorted(source.engine_reads(as_written)) == [(0,), (2,)]

            out = await _is_not_run(source, sql)
            assert out.status is SqlExecutionStatus.ERROR
            assert "branch" in (out.reason or ""), out.reason


class TestSqlServerWithACollationByCase(_TheEngineIsTheOracle):
    """A database created ``COLLATE Latin1_General_100_CS_AS``: ``ORDERS`` is not ``Orders`` and not ``orders``."""

    ANSWERED_THOUGH_THE_ENGINE_REFUSES = (SORT_KEYS | NESTED_TWO_CTES, SORT_KEYS)

    @pytest.fixture
    async def source(self, sqlserver: Engine, monkeypatch: pytest.MonkeyPatch):
        source = _sql_server(sqlserver, monkeypatch, collation="Latin1_General_100_CS_AS")
        yield source
        await source.close()

    async def test_the_engine_reads_no_cte_there_and_the_service_runs_nothing(self, source) -> None:
        assert source.engine_reads(CTE_AS_ASKED) == REFUSED  # no table ORDERS
        assert source.engine_reads(CTE_IN_LOWER_CASE) == [(4,)]  # the stored orders

        await _is_not_run(source, CTE_AS_ASKED)
        await _is_not_run(source, CTE_IN_LOWER_CASE)


class TestMySqlWithTableNamesByCase(_TheEngineIsTheOracle):
    """``lower_case_table_names=0``, the server's default on Linux."""

    @pytest.fixture
    async def source(self, mysql: Engine, monkeypatch: pytest.MonkeyPatch):
        source = _mysql(mysql, monkeypatch)
        yield source
        await source.close()

    async def test_the_engine_reads_no_cte_there_and_the_service_runs_nothing(self, source) -> None:
        assert source.engine_reads(CTE_AS_ASKED) == REFUSED  # no table ORDERS
        assert source.engine_reads(CTE_IN_LOWER_CASE) == [(4,)]  # the stored orders

        await _is_not_run(source, CTE_AS_ASKED)
        await _is_not_run(source, CTE_IN_LOWER_CASE)

    async def test_of_two_ctes_that_differ_only_in_capitals_the_engine_reads_the_one_the_reference_spells(
        self, source
    ) -> None:
        """The outer one, 2 rows: to this server the inner ``ORDERS`` is another name."""
        for name in sorted(NESTED_TWO_CTES):
            assert source.engine_reads(A_CTE[name]) == [(2,)]

            out = await source.service.ask(A_CTE[name])

            assert out.status is SqlExecutionStatus.OK, out.reason
            assert _rows(out) == [(2,)]

    async def test_two_aliases_that_differ_only_in_capitals_are_two_tables_there(self, source) -> None:
        sql = A_TABLE_ALIAS["two table aliases that differ only in capitals"]
        assert source.engine_reads(sql) == [(4, CUSTOMER_IDS[0]), (4, CUSTOMER_IDS[1])]

        out = await source.service.ask(sql)

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert _rows(out) == [(4, CUSTOMER_IDS[0]), (4, CUSTOMER_IDS[1])]


class TestMySqlWithTableNamesWithoutCase(_TheEngineIsTheOracle):
    """``lower_case_table_names=1``: the engine reads the CTE, as SQL Server does."""

    @pytest.fixture
    async def source(self, mysql_names_without_case: Engine, monkeypatch: pytest.MonkeyPatch):
        source = _mysql(mysql_names_without_case, monkeypatch)
        yield source
        await source.close()

    async def test_the_engine_reads_the_cte_and_the_service_does_not_answer_from_the_table(self, source) -> None:
        assert source.engine_reads(CTE_AS_ASKED) == [(2,)]
        assert source.engine_reads(CTE_IN_LOWER_CASE) == [(2,)]

        for sql in (CTE_AS_ASKED, CTE_IN_LOWER_CASE):
            out = await _is_not_run(source, sql)
            assert SPELL_IT in (out.reason or ""), out.reason

    async def test_the_other_two_readings_of_a_cte_name_are_the_stored_table_there_too(self, source) -> None:
        """Scope, not capitals: this server reads the stored table as the one that compares by case does."""
        assert sorted(source.engine_reads(CTE_IN_A_BRANCH)) == [(0,), (4,)]
        assert source.engine_reads(CTE_DECLARED_LATER) == [(4,)]

        for sql, rows in ((CTE_IN_A_BRANCH, [(0,), (4,)]), (CTE_DECLARED_LATER, [(4,)])):
            out = await source.service.ask(sql)

            assert out.status is SqlExecutionStatus.OK, out.reason
            assert sorted(_rows(out)) == rows

    async def test_of_two_ctes_that_differ_only_in_capitals_the_engine_reads_the_inner_one(self, source) -> None:
        for name in sorted(NESTED_TWO_CTES):
            assert source.engine_reads(A_CTE[name]) == [(1,)]

            out = await source.service.ask(A_CTE[name])

            assert out.status is SqlExecutionStatus.OK, out.reason
            assert _rows(out) == [(1,)]


class TestPostgresWithOneSchema(_TheEngineIsTheOracle):
    """The statement goes to the engine as written, and the engine folds both names to one."""

    @pytest.fixture
    async def source(self, postgres: Engine, monkeypatch: pytest.MonkeyPatch):
        source = _postgres(postgres, monkeypatch, second_schema=False)
        yield source
        await source.close()

    async def test_the_cte_is_read(self, source) -> None:
        for sql in (CTE_AS_ASKED, CTE_IN_LOWER_CASE):
            assert source.engine_reads(sql) == [(2,)]

            out = await source.service.ask(sql)

            assert out.status is SqlExecutionStatus.OK, out.reason
            assert _rows(out) == [(2,)]

    async def test_of_two_ctes_that_differ_only_in_capitals_the_engine_reads_the_inner_one(self, source) -> None:
        """1 row; the outer one has 2. A caller without a restriction is answered by the engine as asked."""
        for name in sorted(NESTED_TWO_CTES):
            assert source.engine_reads(A_CTE[name]) == [(1,)]

            out = await source.service.ask(A_CTE[name])

            assert out.status is SqlExecutionStatus.OK, out.reason
            assert _rows(out) == [(1,)]


class TestPostgresWithTwoSchemasOnTheSearchPath(_TheEngineIsTheOracle):
    """There a bare table name is given its registered schema, as on SQL Server and MySQL."""

    @pytest.fixture
    async def source(self, postgres: Engine, monkeypatch: pytest.MonkeyPatch):
        source = _postgres(postgres, monkeypatch, second_schema=True)
        yield source
        await source.close()

    async def test_the_engine_reads_the_cte_and_the_service_does_not_answer_from_the_table(self, source) -> None:
        assert source.engine_reads(CTE_AS_ASKED) == [(2,)]
        assert source.engine_reads(CTE_IN_LOWER_CASE) == [(2,)]

        for sql in (CTE_AS_ASKED, CTE_IN_LOWER_CASE):
            out = await _is_not_run(source, sql)
            assert SPELL_IT in (out.reason or ""), out.reason

    async def test_the_other_two_readings_of_a_cte_name_are_not_answered_from_the_table_either(self, source) -> None:
        """PostgreSQL reads the CTE in a branch that has a WITH of its own, and one declared later under RECURSIVE."""
        assert sorted(source.engine_reads(CTE_IN_A_BRANCH)) == [(0,), (2,)]
        assert source.engine_reads(CTE_DECLARED_LATER) == [(2,)]

        for sql in (CTE_IN_A_BRANCH, CTE_DECLARED_LATER):
            await _is_not_run(source, sql)


class TestWhereTheRuleStopsOnSqlServer:
    """A known issue, kept in sight: SQL Server compares names by more than capitals.

    The service compares a CTE's name with a reference without case and quotes.
    The engine compares them by the collation of the database, which also
    ignores the width of a character and a blank at the end of a name, and on
    an accent-insensitive collation an accent. To the engine the reference is
    the CTE (2 rows); to the service they are two names, ``orders`` is given
    its schema, and the stored table is counted (4).
    """

    WIDTH = "WITH \uff4frders AS (SELECT id FROM customers) SELECT COUNT(*) AS n FROM orders"
    BLANK = 'WITH "orders " AS (SELECT id FROM customers) SELECT COUNT(*) AS n FROM orders'
    ACCENT = "WITH \u00f3rders AS (SELECT id FROM customers) SELECT COUNT(*) AS n FROM orders"

    @pytest.mark.parametrize("collation", ["", "Latin1_General_100_CS_AS"], ids=["default", "by case"])
    async def test_a_name_of_another_width_or_with_a_blank_at_its_end(self, sqlserver, monkeypatch, collation) -> None:
        source = _sql_server(sqlserver, monkeypatch, collation=collation)
        try:
            for sql in (self.WIDTH, self.BLANK):
                assert source.engine_reads(sql) == [(2,)]

                out = await source.service.ask(sql)

                assert out.status is SqlExecutionStatus.OK, out.reason
                assert _rows(out) == [(4,)]
        finally:
            await source.close()

    async def test_a_name_with_an_accent_on_a_collation_without_accents(self, sqlserver, monkeypatch) -> None:
        source = _sql_server(sqlserver, monkeypatch, collation="Latin1_General_100_CI_AI")
        try:
            assert source.engine_reads(self.ACCENT) == [(2,)]

            out = await source.service.ask(self.ACCENT)

            assert out.status is SqlExecutionStatus.OK, out.reason
            assert _rows(out) == [(4,)]
        finally:
            await source.close()
