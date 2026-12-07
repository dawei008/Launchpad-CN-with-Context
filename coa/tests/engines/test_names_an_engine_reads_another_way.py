# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Names an engine reads as something the firewall's tree does not say, asked of the engines themselves.

Two rules of the firewall rest on what an engine does with a name, and each
has one engine that reads the name another way:

* a word that stands for a column of the table (``IDENTITYCOL``, ``ROWGUIDCOL``,
  ``$IDENTITY``, ``$ROWGUID`` on SQL Server; ``_rowid`` on MySQL);
* where a bare table name is a CTE of the statement and where it is the stored
  table of the same name (``table_qualifier.resolves_to_cte``).

For the second the engines are the oracle: every shape below is run on each
engine with a stored table and a CTE of one name that answer differently, and
the firewall may take the name for the CTE only where no engine reads the
stored table.
"""

from __future__ import annotations

import secrets
from typing import Any

import pytest
import sqlglot
import sqlglot.errors
from coa_serve.sql_execution import SqlExecutionStatus
from coa_serve.tier2.engine_text import with_cte_names_of_their_own
from coa_serve.tier2.table_qualifier import resolves_to_cte
from sqlglot import exp

from .conftest import Engine, execute_all
from .test_direct_route import Service

pytestmark = pytest.mark.integ


def _rows(connection: Any, sql: str) -> list[tuple[Any, ...]]:
    cursor = connection.cursor()
    try:
        cursor.execute(sql)
        return [tuple(row) for row in cursor.fetchall()]
    finally:
        cursor.close()


# ── a word that stands for a column of the table ────────────────────────────


@pytest.fixture
async def sql_server_accounts(sqlserver: Engine, monkeypatch: pytest.MonkeyPatch):
    """A table whose identity column and row-GUID column are the ones a grant denies."""
    database, login = f"bank_{secrets.token_hex(4)}", f"coa_reader_{secrets.token_hex(4)}"
    password = f"Rr1!{secrets.token_hex(12)}"
    admin = sqlserver.admin("master")
    execute_all(admin, [f"CREATE DATABASE {database}", f"CREATE LOGIN {login} WITH PASSWORD = '{password}'"])
    admin.close()
    owner = sqlserver.admin(database)
    execute_all(
        owner,
        [
            f"CREATE USER {login} FOR LOGIN {login}",
            "EXEC('CREATE SCHEMA sales')",
            "CREATE TABLE sales.accounts (acct_no int IDENTITY(7770001, 1) PRIMARY KEY, owner nvarchar(20),"
            " balance decimal(12, 2), row_guid uniqueidentifier ROWGUIDCOL NOT NULL DEFAULT NEWID())",
            "INSERT INTO sales.accounts (owner, balance) VALUES (N'张三', 10.00), (N'李四', 20.00)",
            f"GRANT SELECT ON SCHEMA::sales TO {login}",
        ],
    )
    service = Service(
        monkeypatch,
        engine="SQLSERVER",
        port=sqlserver.port,
        database=database,
        user=login,
        password=password,
        tables=[("sales", "accounts")],
    )
    yield service, owner
    owner.close()
    await service.close()


class TestAWordThatStandsForAColumnOnSqlServer:
    IDENTITY = ["IDENTITYCOL", "identitycol", "a.IdentityCol", "$IDENTITY", "a.$identity"]
    ROW_GUID = ["ROWGUIDCOL", "rowguidcol", "a.RowGuidCol", "$ROWGUID"]

    async def test_the_engine_reads_each_word_as_that_column(self, sql_server_accounts) -> None:
        """What the rule rests on: if SQL Server stops reading a word so, this says which."""
        _, owner = sql_server_accounts
        for word in self.IDENTITY:
            assert _rows(owner, f"SELECT {word} FROM sales.accounts a ORDER BY 1") == [(7770001,), (7770002,)], word
        guids = _rows(owner, "SELECT row_guid FROM sales.accounts a ORDER BY 1")
        for word in self.ROW_GUID:
            assert _rows(owner, f"SELECT {word} FROM sales.accounts a ORDER BY 1") == guids, word

    @pytest.mark.parametrize("denied", ["acct_no", "row_guid"])
    async def test_none_of_them_reaches_the_engine_beside_a_denied_column(self, sql_server_accounts, denied) -> None:
        service, _ = sql_server_accounts
        grant = {"columnDenylist": {"accounts": [denied]}}
        # ``$`` cannot start an unquoted name in the dialect statements are written in: quoted there.
        words = [
            "IDENTITYCOL",
            "identitycol",
            "a.IdentityCol",
            "ROWGUIDCOL",
            "a.rowguidcol",
            '"$identity"',
            '"$rowguid"',
        ]
        for word in words:
            for sql in (
                f"SELECT {word} FROM accounts a",
                f"SELECT owner FROM accounts a WHERE {word} IS NOT NULL",
                f"SELECT owner FROM accounts a ORDER BY {word}",
                f"SELECT MAX(CAST({word} AS VARCHAR)) AS m FROM accounts a",
            ):
                out = await service.ask(sql, **grant)

                assert out.status is SqlExecutionStatus.DENIED, (sql, out.status, out.reason)
        assert service.sent == []
        allowed = await service.ask("SELECT owner, balance FROM accounts ORDER BY balance", **grant)
        assert allowed.status is SqlExecutionStatus.OK, allowed.reason
        assert [row["owner"] for row in allowed.rows] == ["张三", "李四"]

    async def test_the_other_words_tried_name_no_column_there(self, sql_server_accounts) -> None:
        """Words that stand for a row or a column on some engine: SQL Server knows none of them as a column."""
        service, owner = sql_server_accounts
        for word in ("ROWID", "_ROWID", "OID", "CTID", "TABLEOID", "XMIN", "ROWNUM", "$ACTION", "$NODE_ID", "$PATH"):
            cursor = owner.cursor()
            with pytest.raises(Exception, match="Invalid column name|Invalid pseudocolumn"):
                cursor.execute(f"SELECT {word} FROM sales.accounts")
            cursor.close()
        # The row's physical address is no column value, and no statement the service reads.
        assert len(_rows(owner, "SELECT %%physloc%% FROM sales.accounts")) == 2
        out = await service.ask("SELECT %%physloc%% FROM accounts", columnDenylist={"accounts": ["acct_no"]})
        assert out.status is not SqlExecutionStatus.OK
        assert service.sent == []

    async def test_for_anyone_the_word_is_the_name_of_a_column_and_there_is_none(self, sql_server_accounts) -> None:
        """A reserved word is written in brackets (``reserved_words``), and in brackets it is a name, not the column
        the engine stands it for: the statement asked for a column called so."""
        service, _ = sql_server_accounts
        for grant in ({}, {"tableAllowlist": ["accounts"]}, {"columnDenylist": {"orders": ["amount"]}}):
            out = await service.ask("SELECT IDENTITYCOL AS n FROM accounts ORDER BY 1", **grant)

            assert out.status is SqlExecutionStatus.ERROR, (grant, out.status)
            assert "Invalid column name 'IDENTITYCOL'" in (out.reason or "")
        assert all("[IDENTITYCOL]" in text for text in service.sent)


@pytest.fixture
async def mysql_accounts(mysql: Engine, monkeypatch: pytest.MonkeyPatch):
    """A database with a table whose integer primary key a grant denies, and a table on no list."""
    suffix = secrets.token_hex(4)
    database, user, password = f"bank_{suffix}", f"coa_reader_{suffix}", secrets.token_hex(16)
    admin = mysql.admin(None)  # type: ignore[arg-type]
    execute_all(
        admin,
        [
            f"CREATE DATABASE {database} CHARACTER SET utf8mb4",
            f"CREATE TABLE {database}.customers (id int PRIMARY KEY, name varchar(50), ssn varchar(20))",
            f"INSERT INTO {database}.customers VALUES (7770001, '张三', 'SSNSECRET-1'),"
            " (7770002, '李四', 'SSNSECRET-2')",
            f"CREATE TABLE {database}.orders (id int PRIMARY KEY, status varchar(20), amount decimal(12, 2))",
            f"INSERT INTO {database}.orders VALUES (1, 'paid', 10.00), (2, 'open', 20.00)",
            f"CREATE TABLE {database}.payroll (id int PRIMARY KEY, salary int)",
            f"INSERT INTO {database}.payroll VALUES (1, 987654321), (2, 123454321)",
            f"CREATE USER '{user}'@'%' IDENTIFIED BY '{password}'",
            f"GRANT SELECT ON {database}.* TO '{user}'@'%'",
        ],
    )
    admin.close()
    # ``payroll`` is in the database and not registered in the data domain.
    service = Service(
        monkeypatch,
        engine="MYSQL",
        port=mysql.port,
        database=database,
        user=user,
        password=password,
        tables=[(database, "customers"), (database, "orders")],
    )
    yield service, mysql.admin(database)
    await service.close()


class TestAWordThatStandsForAColumnOnMySql:
    async def test_rowid_is_the_integer_primary_key_and_is_refused_beside_a_denied_column(self, mysql_accounts) -> None:
        service, admin = mysql_accounts
        assert _rows(admin, "SELECT _rowid FROM customers ORDER BY 1") == [(7770001,), (7770002,)]
        admin.close()

        for sql in ("SELECT _rowid FROM customers", "SELECT name FROM customers ORDER BY _rowid"):
            out = await service.ask(sql, columnDenylist={"customers": ["id"]})
            assert out.status is SqlExecutionStatus.DENIED, (sql, out.reason)
        assert service.sent == []

    async def test_the_other_words_tried_name_no_column_there(self, mysql_accounts) -> None:
        _, admin = mysql_accounts
        for word in ("ROWID", "OID", "CTID", "IDENTITYCOL", "ROWGUIDCOL", "ROWNUM", "my_row_id"):
            cursor = admin.cursor()
            with pytest.raises(Exception, match="Unknown column"):
                cursor.execute(f"SELECT {word} FROM customers")
            cursor.close()
        admin.close()


# ── a CTE, or the stored table of the same name ─────────────────────────────

# Every shape reads the name ``payroll`` once through the alias ``r``. The stored table answers
# 'STORED', the CTE of the statement 'CTE' (a WITH of the operand's own that declares it: 'INNER').
OUTER = "WITH payroll AS (SELECT 'CTE' AS salary)"
RECURSIVE = "WITH RECURSIVE payroll AS (SELECT 'CTE' AS salary)"
READ = "SELECT r.salary FROM payroll r"
OWN = "WITH q AS (SELECT 1 AS n)"
EITHER = "(SELECT 'CTE' AS salary UNION ALL SELECT 'STORED') v"

SHAPES: dict[str, str] = {
    "the statement's own query": f"{OUTER} {READ}",
    "an operand, no parentheses": f"{OUTER} SELECT 'x' AS salary UNION ALL {READ}",
    "an operand in parentheses": f"{OUTER} SELECT 'x' AS salary UNION ALL ({READ})",
    "an operand with a WITH of its own": f"{OUTER} SELECT 'x' AS salary UNION ALL ({OWN} {READ})",
    "the same, UNION": f"{OUTER} SELECT 'x' AS salary UNION ({OWN} {READ})",
    "the same, INTERSECT": f"{OUTER} SELECT 'STORED' AS salary INTERSECT ({OWN} {READ})",
    "the same, EXCEPT": f"{OUTER} ({OWN} {READ}) EXCEPT SELECT 'x' AS salary",
    "the same, the first operand": f"{OUTER} ({OWN} {READ}) UNION ALL SELECT 'x' AS salary",
    "the same, doubled parentheses": f"{OUTER} SELECT 'x' AS salary UNION ALL (({OWN} {READ}))",
    "the same, under WITH RECURSIVE": f"{RECURSIVE} SELECT 'x' AS salary UNION ALL ({OWN} {READ})",
    "the same, three operands": f"{OUTER} SELECT 'x' AS salary UNION ALL ({OWN} {READ}) UNION ALL SELECT 'y'",
    "the same, inside a derived table": (
        f"{OUTER} SELECT t.salary FROM (SELECT 'x' AS salary UNION ALL ({OWN} {READ})) t"
    ),
    "the same, inside a CTE body": (
        f"{OUTER}, other AS (SELECT 'x' AS salary UNION ALL ({OWN} {READ})) SELECT salary FROM other"
    ),
    "the same, read in a subquery of the operand": (
        f"{OUTER} SELECT 'x' AS salary UNION ALL "
        f"({OWN} SELECT 'y' AS salary FROM q WHERE 'STORED' IN ({READ}) OR 'CTE' NOT IN ({READ.replace(' r', ' r2')}))"
    ),
    "the same, joined in the operand": (
        f"{OUTER} SELECT 'x' AS salary UNION ALL ({OWN} SELECT r.salary FROM q CROSS JOIN payroll r)"
    ),
    "an operand whose own WITH declares the name": (
        f"{OUTER} SELECT 'x' AS salary UNION ALL (WITH payroll AS (SELECT 'INNER' AS salary) {READ})"
    ),
    "a derived table": f"{OUTER} SELECT t.salary FROM ({READ}) t",
    "a derived table with a WITH of its own": f"{OUTER} SELECT t.salary FROM ({OWN} {READ}) t",
    "a derived table whose own WITH holds a set operation": (
        f"{OUTER} SELECT t.salary FROM ({OWN} SELECT 'x' AS salary UNION ALL ({READ})) t"
    ),
    "a scalar subquery": f"{OUTER} SELECT (SELECT MAX(r.salary) FROM payroll r) AS salary",
    "a scalar subquery with a WITH of its own": f"{OUTER} SELECT ({OWN} SELECT MAX(r.salary) FROM payroll r) AS salary",
    "an IN subquery": f"{OUTER} SELECT v.salary FROM {EITHER} WHERE v.salary IN ({READ})",
    "an IN subquery with a WITH of its own": (
        f"{OUTER} SELECT v.salary FROM {EITHER} WHERE v.salary IN ({OWN} {READ})"
    ),
    "an EXISTS subquery with a WITH of its own": (
        f"{OUTER} SELECT v.salary FROM {EITHER} WHERE EXISTS ({OWN} SELECT 1 FROM payroll r WHERE r.salary = v.salary)"
    ),
    "a lateral derived table": f"{OUTER} SELECT l.salary FROM (SELECT 1 AS n) d CROSS JOIN LATERAL ({READ}) l",
    "a lateral derived table with a WITH of its own": (
        f"{OUTER} SELECT l.salary FROM (SELECT 1 AS n) d CROSS JOIN LATERAL ({OWN} {READ}) l"
    ),
    "a later CTE's body": f"{OUTER}, other AS ({READ}) SELECT salary FROM other",
    "a later CTE's body with a WITH of its own": f"{OUTER}, other AS ({OWN} {READ}) SELECT salary FROM other",
    "an earlier CTE's body": f"WITH other AS ({READ}), payroll AS (SELECT 'CTE' AS salary) SELECT salary FROM other",
    "an earlier CTE's body under WITH RECURSIVE": (
        f"WITH RECURSIVE other AS ({READ}), payroll AS (SELECT 'CTE' AS salary) SELECT salary FROM other"
    ),
    "the CTE's own body": f"WITH payroll AS ({READ}) SELECT salary FROM payroll",
    "the query, with the CTE declared in a subquery of it": (
        f"{READ} WHERE EXISTS (WITH payroll AS (SELECT 'CTE' AS salary) SELECT 1 FROM payroll)"
    ),
    "an operand of a set operation that is an operand itself": (
        f"{OUTER} SELECT 'x' AS salary UNION ALL (SELECT 'y' AS salary UNION ALL ({OWN} {READ}))"
    ),
    "an operand with its own WITH, the set operation's WITH inside a derived table": (
        f"SELECT t.salary FROM ({OUTER} SELECT 'x' AS salary UNION ALL ({OWN} {READ})) t"
    ),
    "an operand without a WITH whose derived table has one": (
        f"{OUTER} SELECT 'x' AS salary UNION ALL (SELECT t.salary FROM ({OWN} {READ}) t)"
    ),
    "an operand with an order and a row limit": (
        f"{OUTER} SELECT 'x' AS salary UNION ALL (SELECT r.salary FROM payroll r ORDER BY 1 LIMIT 1)"
    ),
    "a subquery in the select list of an operand": (
        f"{OUTER} SELECT 'x' AS salary UNION ALL SELECT (SELECT MAX(r.salary) FROM payroll r)"
    ),
    "a lateral derived table in an operand with a WITH of its own": (
        f"{OUTER} SELECT 'x' AS salary UNION ALL "
        f"({OWN} SELECT l.salary FROM q CROSS JOIN LATERAL (SELECT r.salary FROM payroll r) l)"
    ),
    "a derived table whose own WITH declares the name": (
        f"{OUTER} SELECT t.salary FROM (WITH payroll AS (SELECT 'INNER' AS salary) {READ}) t"
    ),
    "the recursive part of the CTE itself": (
        "WITH RECURSIVE payroll AS (SELECT 'CTE' AS salary UNION ALL SELECT r.salary FROM payroll r WHERE 1 = 0) "
        "SELECT salary FROM payroll"
    ),
    "the recursive part of a later CTE": (
        "WITH RECURSIVE payroll AS (SELECT 'CTE' AS salary), other AS "
        "(SELECT 'x' AS salary UNION ALL SELECT r.salary FROM payroll r CROSS JOIN other WHERE other.salary = 'x') "
        "SELECT salary FROM other"
    ),
    "a name that differs in case": f"{OUTER} SELECT r.salary FROM PAYROLL r",
}


def _the_firewall_takes_it_for_a_cte(sql: str) -> bool:
    references = [table for table in sqlglot.parse_one(sql, read="trino").find_all(exp.Table) if table.alias == "r"]
    assert len(references) == 1, sql
    return resolves_to_cte(references[0])


def _read_by(connection: Any, sql: str) -> str:
    """Which relation the engine read for the name: 'STORED', 'CTE', 'INNER', or 'REFUSED' when it runs no such text."""
    try:
        values = {value for row in _rows(connection, sql) for value in row}
    except Exception:  # noqa: BLE001  (each driver has its own error; the engine does not run this shape)
        connection.rollback()
        return "REFUSED"
    for answer in ("STORED", "INNER", "CTE"):
        if answer in values:
            return answer
    return "NEITHER"


@pytest.fixture
def stored_payroll_everywhere(postgres: Engine, mysql: Engine, sqlserver: Engine):
    """One connection per engine, where the bare name ``payroll`` is a stored table that answers 'STORED'."""
    suffix = secrets.token_hex(4)
    pg = postgres.admin("postgres")
    execute_all(
        pg,
        [
            f"CREATE SCHEMA scope_{suffix}",
            f"CREATE TABLE scope_{suffix}.payroll (salary text)",
            f"INSERT INTO scope_{suffix}.payroll VALUES ('STORED')",
            f"SET search_path TO scope_{suffix}",
        ],
    )
    root = mysql.admin(None)  # type: ignore[arg-type]
    execute_all(
        root,
        [
            f"CREATE DATABASE scope_{suffix} CHARACTER SET utf8mb4",
            f"CREATE TABLE scope_{suffix}.payroll (salary varchar(20))",
            f"INSERT INTO scope_{suffix}.payroll VALUES ('STORED')",
        ],
    )
    root.close()
    my = mysql.admin(f"scope_{suffix}")
    master = sqlserver.admin("master")
    execute_all(master, [f"CREATE DATABASE scope_{suffix}"])
    master.close()
    ms = sqlserver.admin(f"scope_{suffix}")
    execute_all(ms, ["CREATE TABLE payroll (salary varchar(20))", "INSERT INTO payroll VALUES ('STORED')"])
    yield {"PostgreSQL": pg, "MySQL": my, "SQL Server": ms}
    for connection in (pg, my, ms):
        connection.close()


class TestACteOrTheStoredTable:
    def test_the_firewall_takes_a_name_for_a_cte_only_where_no_engine_reads_the_stored_table(
        self, stored_payroll_everywhere
    ) -> None:
        readings = {
            name: {engine: _read_by(connection, sql) for engine, connection in stored_payroll_everywhere.items()}
            for name, sql in SHAPES.items()
        }

        escaped = {
            name: read
            for name, read in readings.items()
            if _the_firewall_takes_it_for_a_cte(SHAPES[name]) and "STORED" in read.values()
        }
        assert escaped == {}, "judged as a CTE of the statement, read by an engine as the stored table"
        # The oracle did look: these are run, and read as said, by the engine named.
        assert readings["the statement's own query"] == {"PostgreSQL": "CTE", "MySQL": "CTE", "SQL Server": "CTE"}
        assert readings["an operand with a WITH of its own"]["MySQL"] == "STORED"
        assert readings["an operand with a WITH of its own"]["PostgreSQL"] == "CTE"
        assert readings["an operand in parentheses"]["MySQL"] == "CTE"
        assert readings["a derived table with a WITH of its own"]["MySQL"] == "CTE"
        assert readings["the CTE's own body"]["PostgreSQL"] == "STORED"
        assert readings["an operand whose own WITH declares the name"]["MySQL"] == "INNER"
        assert readings["an operand of a set operation that is an operand itself"]["MySQL"] == "STORED"
        assert readings["an operand with its own WITH, the set operation's WITH inside a derived table"]["MySQL"] == (
            "STORED"
        )
        assert readings["a lateral derived table with a WITH of its own"]["MySQL"] == "CTE"
        assert readings["an earlier CTE's body under WITH RECURSIVE"]["MySQL"] == "STORED"

    def test_the_shapes_the_firewall_checks_as_the_stored_table_although_these_engines_read_the_cte(
        self, stored_payroll_everywhere
    ) -> None:
        """The other direction: where the rule is stricter than the three engines here, and why it stays so."""
        over_checked = set()
        for name, sql in SHAPES.items():
            read = {_read_by(connection, sql) for connection in stored_payroll_everywhere.values()} - {"REFUSED"}
            if read and read <= {"CTE", "INNER"} and not _the_firewall_takes_it_for_a_cte(sql):
                over_checked.add(name)

        assert over_checked == {
            # MySQL 8.4 hides from such an operand the WITH of the set operation it belongs to, and not one
            # declared further out. The rule hides both: an operand nested in another operand does read the
            # stored table, and where the line runs between the two is MySQL's to move.
            "the same, inside a derived table",
            "the same, inside a CTE body",
            # MySQL looks the other spelling up as a stored table (and finds none here).
            "a name that differs in case",
        }


DIALECT = {"PostgreSQL": "postgres", "MySQL": "mysql", "SQL Server": "tsql"}


class TestACteUnderANameNoTableHas:
    """For a restricted caller each CTE is renamed before the statement is written (``engine_text``).

    Then it no longer matters where an engine's scope rule differs from the
    firewall's: a reference judged as the CTE reads the CTE or nothing, and a
    reference judged as the stored table cannot be bound to a CTE that is now
    called something else.
    """

    def test_each_engine_reads_what_was_judged_or_runs_nothing(self, stored_payroll_everywhere) -> None:
        differs, not_written, ran = {}, set(), 0
        for name, sql in SHAPES.items():
            judged_as_cte = _the_firewall_takes_it_for_a_cte(sql)
            try:
                renamed = with_cte_names_of_their_own(sqlglot.parse_one(sql, read="trino"))
            except sqlglot.errors.UnsupportedError:
                not_written.add(name)  # the engines read the name two ways: no text is written for such a caller
                continue
            for engine, connection in stored_payroll_everywhere.items():
                read = _read_by(connection, renamed.sql(dialect=DIALECT[engine]))
                ran += read != "REFUSED"
                allowed = {"CTE", "INNER", "REFUSED", "NEITHER"} if judged_as_cte else {"STORED", "REFUSED", "NEITHER"}
                if read not in allowed:
                    differs[(name, engine)] = read

        assert differs == {}
        # The shapes the firewall's own rule refuses to take for a CTE while some engine does.
        assert not_written == {
            "an operand with a WITH of its own",
            "the same, UNION",
            "the same, INTERSECT",
            "the same, EXCEPT",
            "the same, the first operand",
            "the same, doubled parentheses",
            "the same, under WITH RECURSIVE",
            "the same, three operands",
            "the same, inside a derived table",
            "the same, inside a CTE body",
            "the same, read in a subquery of the operand",
            "the same, joined in the operand",
            "an earlier CTE's body under WITH RECURSIVE",
            "an operand of a set operation that is an operand itself",
            "an operand with its own WITH, the set operation's WITH inside a derived table",
            "a lateral derived table in an operand with a WITH of its own",
            "a name that differs in case",
        }
        assert ran > 50

    def test_without_the_firewall_s_rule_for_set_operands_mysql_finds_no_table_where_it_read_the_stored_one(
        self, stored_payroll_everywhere, monkeypatch
    ) -> None:
        """MySQL's reading of such an operand, with the list rule switched off: renaming alone holds it."""
        from coa_serve.tier2 import table_qualifier

        monkeypatch.setattr(table_qualifier, "_has_a_with_of_its_own", lambda operand: False)
        sql = SHAPES["an operand with a WITH of its own"]
        assert _the_firewall_takes_it_for_a_cte(sql)

        renamed = with_cte_names_of_their_own(sqlglot.parse_one(sql, read="trino"))

        assert _read_by(stored_payroll_everywhere["MySQL"], sql) == "STORED"
        assert _read_by(stored_payroll_everywhere["MySQL"], renamed.sql(dialect="mysql")) == "REFUSED"
        assert _read_by(stored_payroll_everywhere["PostgreSQL"], renamed.sql(dialect="postgres")) == "CTE"


class TestTheOperandOfASetOperationOnMySql:
    """Through the product: a table on no list, an unregistered one, a denied column."""

    OPERAND = "(WITH q AS (SELECT 2 AS id) SELECT salary FROM payroll)"

    async def test_the_engine_reads_the_stored_table_there(self, mysql_accounts) -> None:
        _, admin = mysql_accounts
        sql = f"WITH payroll AS (SELECT 1 AS id) SELECT 1 AS salary UNION ALL {self.OPERAND}"

        assert sorted(_rows(admin, sql)) == [(1,), (123454321,), (987654321,)]
        admin.close()

    @pytest.mark.parametrize(
        "grant",
        [{"tableAllowlist": ["orders", "customers"]}, {"columnDenylist": {"customers": ["ssn"]}}],
        ids=["tables", "columns"],
    )
    async def test_a_table_the_caller_may_not_read_is_refused(self, mysql_accounts, grant) -> None:
        service, admin = mysql_accounts
        admin.close()
        for sql in (
            f"WITH payroll AS (SELECT id FROM orders) SELECT 1 AS salary UNION ALL {self.OPERAND}",
            f"WITH payroll AS (SELECT id FROM orders) {self.OPERAND} UNION SELECT amount FROM orders",
            f"WITH payroll AS (SELECT id FROM orders) SELECT id FROM orders EXCEPT ({self.OPERAND})",
        ):
            out = await service.ask(sql, **grant)

            assert out.status is SqlExecutionStatus.DENIED, (sql, out.status, out.reason)
        assert service.sent == []

    async def test_a_denied_column_of_the_stored_table_is_refused(self, mysql_accounts) -> None:
        service, admin = mysql_accounts
        admin.close()
        sql = (
            "WITH customers AS (SELECT status AS ssn FROM orders) SELECT ssn FROM customers "
            "UNION ALL (WITH q AS (SELECT 2 AS id) SELECT ssn FROM customers)"
        )

        out = await service.ask(sql, columnDenylist={"customers": ["ssn"]})

        assert out.status is SqlExecutionStatus.DENIED, out.reason
        assert service.sent == []
        assert "SSNSECRET" not in repr(out)

    async def test_the_same_statement_without_the_operand_s_with_still_runs(self, mysql_accounts) -> None:
        """The CTE is what MySQL reads there, so the grant is not asked about the stored table."""
        service, admin = mysql_accounts
        admin.close()
        sql = (
            "WITH payroll AS (SELECT id AS salary FROM orders) SELECT salary FROM payroll "
            "UNION ALL (SELECT salary FROM payroll)"
        )

        out = await service.ask(sql, tableAllowlist=["orders", "customers"])

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert sorted(row["salary"] for row in out.rows) == [1, 1, 2, 2]
