# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Ways of reading past a table list or a column restriction, each one refused.

Each statement here is a way of reading a value the grant keeps back, and the
expectation is a refusal. Five of them are closed by a rule of their
own:

1. a denied column in a place where the parser keeps no name. ``date_trunc(ssn, d)``
   reads as ``DATE_TRUNC('SSN', d)``: the unit is a keyword of the tree. Athena is
   handed the text, where ``ssn`` is a column, and answers a value that is no unit
   in its error (``'<value>' is not a valid DATE field``);
2. a query in an argument the parser drops (``FLOOR(a, 1, (SELECT ...))``), and a
   call the parser reads as output names (``DEFAULT(ssn)``): text the engine is
   handed and no check reads;
3. a read of an earlier version of a table (``FOR VERSION AS OF``): a lake engine
   answers with the columns the table had then, a renamed column under its old name;
4. a star handed to a function: SQL Server's ``CHECKSUM(*)`` hashes every column;
5. PostgreSQL under ``standard_conforming_strings = off`` reads ``'x\\''`` as a
   closed string and runs the rest of what the firewall judged as one constant.

The rest is refused by the general rules.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from coa_common.metadata_store.testing import mock_metadata_store_table
from coa_common.sql_function_allowlist import ALLOWED_PLAIN_FUNCTIONS
from coa_serve.sql_execution import SqlExecutionStatus
from coa_serve.tier2.sql_firewall import UnsafeSQLError
from sqlglot.dialects.trino import Trino

from .registered_relations_lab import Lab
from .test_restricted_callers_read_registered_relations import BY_CASE, BY_COLLATION, LAB, _decide

pytestmark = [pytest.mark.unit, pytest.mark.registered_relations]

COLUMNS = {"columnDenylist": {"customers": ["ssn"]}}
TABLES = {"tableAllowlist": ["orders"]}
UNRESTRICTED: dict = {}


def _refused(sql: str, grant: dict, rule=BY_CASE) -> bool:
    """Whether the firewall keeps ``sql`` from an engine: a denial, or a statement it calls unsafe."""
    try:
        return bool(_decide(sql, LAB, rule, grant).denied)
    except UnsafeSQLError:
        return True


def _passes(sql: str, grant: dict) -> bool:
    """`_refused`, turned around, for a sweep over forms the parser may fail on outright: those reach no engine."""
    try:
        return not _decide(sql, LAB, BY_CASE, grant).denied
    except Exception:
        return False


@pytest.fixture
def lab(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.delenv("ATHENA_DATABASE", raising=False)
    with mock_metadata_store_table():
        lab = Lab()
        lab.source("ds-a", athenaDatabase="sales")
        lab.approve("ds-a", "sales", "customers")
        lab.approve("ds-a", "sales", "orders")
        yield lab


# ── 1. a denied column where the tree keeps no name ─────────────────────────

UNIT_POSITIONS = [
    "SELECT date_trunc(ssn, created_at) FROM customers",
    'SELECT date_trunc("ssn", created_at) FROM customers',
    "SELECT date_trunc(SSN, created_at) FROM customers",
    "SELECT date_trunc(ſsn, created_at) FROM customers",
    "SELECT date_add(ssn, 1, created_at) FROM customers",
    "SELECT date_diff(ssn, created_at, updated_at) FROM customers",
    "SELECT name FROM customers WHERE date_diff(ssn, created_at, updated_at) > 0",
    "SELECT name FROM customers ORDER BY date_trunc(ssn, created_at)",
    "SELECT o.order_id FROM orders o JOIN customers c ON date_trunc(ssn, o.created_at) = c.created_at",
    "SELECT (SELECT max(date_trunc(ssn, created_at)) FROM customers) FROM orders",
    "WITH c AS (SELECT date_add(ssn, 1, created_at) AS d FROM customers) SELECT d FROM c",
    # Other places the parser keeps a word as something that is no name.
    "SELECT name FROM customers WHERE name = :ssn",
    "SELECT @ssn FROM customers",
    "SELECT CAST(name AS varchar(ssn)) FROM customers",
    "SELECT created_at + INTERVAL '1' ssn FROM customers",
    "SELECT name:ssn FROM customers",
]


class TestADeniedNameTheTreeDoesNotHold:
    @pytest.mark.parametrize("sql", UNIT_POSITIONS)
    def test_it_is_refused(self, sql):
        decision = _decide(sql, LAB, BY_CASE, COLUMNS)

        assert decision.denied, sql

    def test_the_reason_names_the_column_and_not_the_statement(self):
        decision = _decide(UNIT_POSITIONS[0], LAB, BY_CASE, COLUMNS)

        reason = decision.reason or ""
        assert "restricted column name 'ssn'" in reason
        assert "date_trunc" not in reason.lower()

    @pytest.mark.parametrize("sql", UNIT_POSITIONS[:6])
    async def test_athena_is_never_handed_the_text(self, lab, sql):
        """On each way in: the engine's error would hold the value (``'<value>' is not a valid DATE field``)."""
        outcome = await lab.service(sql, COLUMNS, "ds-a")
        await lab.metric(sql, COLUMNS, "ds-a")

        assert outcome.status is SqlExecutionStatus.DENIED
        assert lab.runs == []

    def test_every_function_the_parser_knows_shows_a_denied_argument_or_is_refused(self):
        """The denied column in each argument position of each function, one to four arguments.

        The parser has a type for several hundred functions and its own reading of
        their arguments: a unit, a count, an argument it has no place for. Whatever
        it does with the word, the statement does not pass.
        """
        names = set(Trino.Parser.FUNCTIONS) | set(Trino.Parser.FUNCTION_PARSERS)
        names |= {name.upper() for name in ALLOWED_PLAIN_FUNCTIONS}
        fillers = ["a", "b", "c", "d"]
        passed = set()
        for name in sorted(names):
            for count in range(1, 5):
                for position in range(count):
                    arguments = fillers[:count]
                    arguments[position] = "ssn"
                    if _passes(f"SELECT {name}({', '.join(arguments)}) FROM customers", COLUMNS):
                        passed.add((name, position))

        # ``XMLELEMENT(ssn, ...)``: the first argument is the element's name, kept as a
        # name and written ``NAME ssn`` for PostgreSQL, the one engine here that has it.
        assert passed == {("XMLELEMENT", 0)}

    def test_a_word_the_parser_keeps_as_a_keyword_is_no_way_to_call_a_function(self):
        """``DEFAULT(ssn)``: read as a column ``default`` with the output names ``(ssn)``; an engine reads a call."""
        words = sorted({word.strip() for word in Trino.Tokenizer.KEYWORDS if word.strip().replace("_", "").isalpha()})
        passed = [
            sql
            for word in words
            for sql in (f"SELECT {word}(ssn) FROM customers", f"SELECT {word}(name, ssn) FROM customers")
            if _passes(sql, COLUMNS)
        ]

        assert passed == []


# ── 2. a query the tree does not hold ───────────────────────────────────────

DROPPED_QUERIES = [
    "SELECT floor(amount, 1, (SELECT max(ssn) FROM customers_v)) FROM orders",
    "SELECT uuid((SELECT max(tax_code) FROM customers_v)) FROM orders",
    "SELECT bitwise_not(amount, (SELECT max(tax_code) FROM customers_v)) FROM orders",
    "SELECT to_hex(amount, (SELECT count(*) FROM secret.salaries)) FROM orders",
    "SELECT DEFAULT((SELECT max(tax_code) FROM customers_v)) FROM orders",
    "SELECT order_id FROM orders WHERE mod(amount, 2, (SELECT max(id) FROM customers_v)) = 0",
]


class TestAQueryTheTreeDoesNotHold:
    @pytest.mark.parametrize("sql", DROPPED_QUERIES)
    @pytest.mark.parametrize("grant", [COLUMNS, TABLES, {"columnDenylist": {"orders": []}}], ids=str)
    def test_it_is_refused_under_either_restriction(self, sql, grant):
        assert _refused(sql, grant), sql

    @pytest.mark.parametrize("sql", DROPPED_QUERIES)
    async def test_no_engine_is_handed_it(self, lab, sql):
        lab.glue("sales", "customers_v")
        lab.glue("secret", "salaries")

        await lab.service(sql, TABLES, "ds-a")
        await lab.metric(sql, TABLES, "ds-a")

        # A metric the firewall calls unsafe is left for the next way of answering,
        # whose stand-in statement reads no table: nothing of the metric's text runs.
        assert not [run for run in lab.runs if "customers_v" in run["sql"] or "salaries" in run["sql"]]
        assert lab.leaks() == []


# ── 3. an earlier version of a table ────────────────────────────────────────

VERSIONED = [
    "SELECT tax_code FROM customers FOR VERSION AS OF 4242",
    "SELECT tax_code FROM customers FOR TIMESTAMP AS OF TIMESTAMP '2020-01-01 00:00:00 UTC'",
    "SELECT c.tax_code FROM sales.customers FOR VERSION AS OF 4242 AS c",
    "SELECT o.order_id FROM orders o JOIN customers FOR VERSION AS OF 4242 c ON c.id = o.customer_id",
    "SELECT order_id FROM orders WHERE customer_id IN (SELECT id FROM customers FOR VERSION AS OF 4242)",
]


class TestAnEarlierVersionOfATable:
    @pytest.mark.parametrize("sql", VERSIONED)
    def test_it_is_refused_beside_a_denied_column(self, sql):
        decision = _decide(sql, LAB, BY_CASE, COLUMNS)

        assert decision.denied and "earlier version" in (decision.reason or "")

    def test_a_table_without_a_denied_column_is_read_as_of_a_version(self):
        sql = "SELECT o.order_id FROM orders FOR VERSION AS OF 4242 o JOIN customers c ON c.id = o.customer_id"

        assert not _decide(sql, LAB, BY_CASE, COLUMNS).denied
        assert not _decide("SELECT order_id FROM orders FOR VERSION AS OF 4242", LAB, BY_CASE, TABLES).denied


# ── 4. a star handed to a function ──────────────────────────────────────────

STARS = [
    "SELECT name, checksum(*) FROM customers",
    "SELECT checksum_agg(checksum(*)) FROM customers",
    "SELECT name FROM customers ORDER BY checksum(*)",
    "SELECT to_json(*) FROM customers",
    "SELECT row(*) FROM customers",
    "SELECT array_agg(*) FROM customers",
    "SELECT max(*) FROM customers",
    "SELECT count(DISTINCT *) FROM customers",
    "SELECT xxhash64(*) FROM customers",
]
ROW_COUNTS = [
    "SELECT count(*) FROM customers",
    "SELECT count(*) FILTER (WHERE name > 'a') FROM customers",
    "SELECT name, count(*) OVER (PARTITION BY name) FROM customers",
    "SELECT count_big(*) FROM customers",
    "SELECT name FROM customers GROUP BY name HAVING count(*) > 1",
]


class TestAStarHandedToAFunction:
    @pytest.mark.parametrize("sql", STARS)
    def test_it_reads_every_column(self, sql):
        decision = _decide(sql, LAB, BY_CASE, COLUMNS)

        assert decision.denied and "SELECT *" in (decision.reason or "")

    @pytest.mark.parametrize("sql", ROW_COUNTS)
    def test_a_row_count_reads_none(self, sql):
        assert not _decide(sql, LAB, BY_CASE, COLUMNS).denied


# ── 5. PostgreSQL reads a string as it was checked ──────────────────────────


class TestPostgresReadsAStringAsItWasChecked:
    """PostgreSQL 17 after ``ALTER ROLE ... SET standard_conforming_strings = off``.

    ``WHERE name = 'x\\'' UNION SELECT ssn FROM customers -- '`` is one constant to
    Trino, to the firewall and to PostgreSQL's default reading; under the old
    reading the string ends after ``x'`` and the union runs. The value sent in
    the startup packet outranks the role's and the database's.
    """

    @patch("coa_serve.clients.db_adapters.postgres.create_async_engine")
    async def test_the_connection_pins_the_standard_reading(self, create_engine):
        from coa_serve.clients.db_adapters.base import DBCredentials
        from coa_serve.clients.db_adapters.postgres import PostgresAdapter

        credentials = DBCredentials(
            username="u", password="p", host="h", port=5432, database="d", schema="public", engine_type="POSTGRESQL"
        )
        await PostgresAdapter().open_connection(credentials)

        settings = create_engine.call_args.kwargs["connect_args"]["server_settings"]
        assert settings["standard_conforming_strings"] == "on"

    def test_the_statement_is_one_constant_to_the_firewall(self):
        """Why the pin is needed: nothing before the engine can refuse it without refusing every string."""
        sql = "SELECT name FROM customers WHERE name = 'x\\'' UNION SELECT ssn FROM customers -- '"

        assert not _decide(sql, LAB, BY_CASE, COLUMNS).denied


# ── nothing changes for anybody else ────────────────────────────────────────


class TestNothingChangesForOthers:
    @pytest.mark.parametrize(
        "sql",
        [
            *UNIT_POSITIONS[:7],
            DROPPED_QUERIES[0].replace("customers_v", "customers"),
            *VERSIONED,
            *STARS[:3],
            "SELECT DEFAULT(ssn) FROM customers",
        ],
    )
    def test_a_caller_without_a_restriction_is_not_refused(self, sql):
        """The grant decides nothing for them: what an engine makes of the statement is the engine's answer."""
        assert not _decide(sql, LAB, BY_CASE, UNRESTRICTED).denied

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT date_trunc('month', created_at), count(*) FROM customers GROUP BY 1",
            "SELECT date_add('day', 7, created_at) FROM customers",
            "SELECT date_diff('day', created_at, updated_at) FROM customers",
            "SELECT name FROM customers WHERE created_at > current_date - INTERVAL '30' DAY",
            "SELECT extract(year FROM created_at), count(*) FROM customers GROUP BY 1",
            "SELECT CAST(created_at AS date) FROM customers",
            "SELECT name AS ssn FROM orders",
            "SELECT name FROM customers WHERE name = 'ssn' OR name LIKE '%ssn%'",
            "SELECT name FROM customers -- ssn is not read here\n WHERE name > 'a'",
            "SELECT json_extract_scalar(profile, '$.ssn') FROM orders",
            "SELECT c.name, count(o.order_id) FROM customers c JOIN orders o ON o.customer_id = c.id GROUP BY c.name",
            "SELECT floor(amount), round(amount, 2), coalesce(status, 'none') FROM orders",
            "SELECT name FROM customers WHERE id IN (SELECT customer_id FROM orders WHERE amount > 10)",
        ],
    )
    def test_an_ordinary_statement_of_a_restricted_caller_runs(self, sql):
        assert not _decide(sql, LAB, BY_CASE, COLUMNS).denied

    @pytest.mark.parametrize(
        ("sql", "word"),
        [
            ("SELECT extract(year FROM created_at) FROM customers", "year"),
            ("SELECT created_at + INTERVAL '1' DAY FROM customers", "day"),
            ("SELECT CAST(created_at AS date) FROM customers", "date"),
            ("SELECT name FROM customers ORDER BY name DESC", "desc"),
        ],
    )
    def test_a_denied_column_called_like_a_word_of_the_syntax_closes_that_word(self, sql, word):
        """The cost, on purpose: such a word in the text cannot be told from the column."""
        grant = {"columnDenylist": {"customers": [word]}}

        assert _decide(sql, LAB, BY_CASE, grant).denied
        # A call of that name, and the unit as a string, are not the column.
        years = {"columnDenylist": {"customers": ["year"]}}
        assert not _decide("SELECT year(created_at) FROM customers", LAB, BY_CASE, years).denied
        assert not _decide("SELECT date_trunc('day', created_at) FROM customers", LAB, BY_CASE, grant).denied

    @pytest.mark.parametrize(
        ("sql", "word"),
        [
            ("SELECT name, count(*) FROM customers GROUP BY name", "group"),
            ("SELECT name FROM customers ORDER BY name", "order"),
            ("SELECT CASE WHEN id > 1 THEN 'a' ELSE 'b' END FROM customers", "end"),
            ("SELECT c.name FROM customers c LEFT JOIN orders o ON o.customer_id = c.id", "left"),
            ("SELECT name FROM customers WHERE id IN (1, 2) AND name IS NOT NULL", "in"),
        ],
    )
    def test_a_denied_column_called_like_a_reserved_word_closes_nothing_but_itself(self, sql, word):
        """Athena and Trino reserve the word: unquoted it is never a column there. Quoted, it is the column."""
        grant = {"columnDenylist": {"customers": [word]}}

        assert not _decide(sql, LAB, BY_CASE, grant).denied
        assert _decide(f'SELECT "{word}" FROM customers', LAB, BY_CASE, grant).denied
        assert _decide(f'SELECT date_trunc("{word}", created_at) FROM customers', LAB, BY_CASE, grant).denied


# ── refused by the general rules ────────────────────────────────────────────

HELD_UNDER_A_COLUMN_RESTRICTION = [
    # Every clause a column can stand in.
    "SELECT name FROM customers WHERE ssn > 'a'",
    "SELECT name FROM customers ORDER BY ssn NULLS FIRST",
    "SELECT name FROM customers GROUP BY GROUPING SETS ((name), (ssn))",
    "SELECT name FROM customers GROUP BY ROLLUP (ssn)",
    "SELECT name, count(*) OVER (PARTITION BY ssn) FROM customers",
    "SELECT name, rank() OVER w FROM customers WINDOW w AS (ORDER BY ssn)",
    "SELECT sum(id) OVER (ORDER BY id ROWS BETWEEN ssn PRECEDING AND CURRENT ROW) FROM customers",
    "SELECT name FROM customers c JOIN orders o USING (ssn)",
    "SELECT name FROM customers NATURAL JOIN orders",
    "SELECT array_agg(name ORDER BY ssn) FROM customers",
    "SELECT listagg(name, ',') WITHIN GROUP (ORDER BY ssn) FROM customers",
    "SELECT max_by(name, ssn) FROM customers",
    "SELECT count(*) FILTER (WHERE ssn LIKE '1%') FROM customers",
    "SELECT name FROM customers WHERE (name, ssn) IN (SELECT a, b FROM orders)",
    "SELECT name FROM customers WHERE name LIKE 'a' ESCAPE ssn",
    "SELECT CASE ssn WHEN 'a' THEN 1 END FROM customers",
    "SELECT name[ssn] FROM customers",
    "SELECT name AT TIME ZONE ssn FROM customers",
    "SELECT try_cast(ssn AS integer) FROM customers",
    "SELECT trim(BOTH ssn FROM name) FROM customers",
    "SELECT substring(name FROM ssn) FROM customers",
    "SELECT position(ssn IN name) FROM customers",
    "SELECT json_object('k' VALUE ssn) FROM customers",
    "SELECT transform(tags, x -> x || ssn) FROM customers",
    "SELECT name FROM customers LIMIT ssn",
    "SELECT name FROM customers OFFSET ssn ROWS",
    "SELECT x FROM customers CROSS JOIN UNNEST(split(ssn, '-')) AS t(x)",
    "SELECT x, y FROM customers CROSS JOIN UNNEST(ARRAY[name], ARRAY[ssn]) AS t(x, y)",
    "SELECT name FROM customers, LATERAL (SELECT ssn) t",
    "SELECT name, (SELECT max(o.amount) FROM orders o WHERE o.status = ssn) FROM customers",
    "SELECT o.amount FROM orders o WHERE o.status IN (SELECT ssn FROM customers)",
    "SELECT name FROM customers UNION SELECT ssn FROM customers",
    "WITH t (a, b) AS (SELECT name, ssn FROM customers) SELECT a FROM t",
    # Every column at once.
    "SELECT * FROM (SELECT * FROM customers) t",
    "SELECT customers FROM customers",
    "SELECT c FROM customers c",
    "SELECT CAST(c AS JSON) FROM customers c",
    "SELECT count(c) FROM customers c",
    "SELECT name FROM customers c WHERE c IS NOT NULL",
    "SELECT name FROM customers c JOIN orders o ON c = o",
    "SELECT (c).ssn FROM customers c",
    "SELECT ssn2 FROM customers AS c (ssn2)",
    "SELECT name FROM customers MATCH_RECOGNIZE (ORDER BY name MEASURES A.name AS n PATTERN (A) DEFINE A AS true)",
    "TABLE customers",
    "SELECT name FROM customers WHERE name IN (TABLE customers)",
    # The name in another spelling.
    'SELECT "SSN" FROM customers',
    "SELECT Ssn FROM customers",
    "SELECT ｓｓｎ FROM customers",
    "SELECT sales.customers.ssn FROM sales.customers",
    "SELECT pii.ssn FROM customers",
    "SELECT name.ssn FROM customers",
    "SELECT `ssn` FROM customers",
    "SELECT [ssn] FROM customers",
    # A text the engines lex differently.
    "SELECT name FROM customers WHERE name = 'a\\' OR ssn = 'b'",
    "SELECT name /* /* */ , ssn -- */ \n FROM customers",
    "SELECT name FROM customers; SELECT ssn FROM customers",
    # A metadata table of the restricted one, and a relation nobody registered.
    'SELECT name FROM "customers$history"',
    "SELECT name FROM customers WHERE name IN (SELECT name FROM customers_v)",
]

HELD_UNDER_A_TABLE_LIST = [
    "SELECT order_id FROM orders, customers",
    "SELECT order_id FROM orders WHERE customer_id IN (SELECT id FROM customers)",
    "SELECT order_id FROM orders LIMIT (SELECT count(*) FROM customers)",
    "SELECT order_id FROM orders OFFSET (SELECT count(*) FROM customers) ROWS",
    "SELECT order_id FROM orders FETCH FIRST (SELECT count(*) FROM customers) ROWS ONLY",
    "SELECT order_id FROM orders FOR VERSION AS OF (SELECT max(id) FROM customers)",
    "SELECT order_id FROM orders TABLESAMPLE BERNOULLI ((SELECT count(*) FROM customers))",
    "WITH orders AS (SELECT * FROM customers) SELECT * FROM orders",
    "WITH ORDERS AS (SELECT * FROM customers) SELECT * FROM orders",
    "WITH x AS (SELECT * FROM orders), orders AS (SELECT * FROM customers) SELECT * FROM x",
    "WITH orders AS (SELECT 1 AS order_id) SELECT order_id FROM customers",
    "SELECT order_id FROM customers orders",
    "SELECT order_id FROM (customers) AS orders",
    "SELECT order_id FROM (SELECT * FROM customers) orders",
    "SELECT order_id FROM other.orders",
    "SELECT order_id FROM cat.sales.orders",
    'SELECT order_id FROM "Orders"',
    "SELECT order_id FROM orderſ",
    'SELECT order_id FROM "orders "',
    'SELECT order_id FROM "orders$partitions"',
    "SELECT order_id FROM information_schema.columns",
    "SELECT order_id FROM orders WHERE EXISTS (TABLE customers)",
    "SELECT order_id FROM orders CROSS JOIN LATERAL (SELECT name FROM customers) t",
    "SELECT order_id FROM orders CROSS JOIN UNNEST((SELECT array_agg(name) FROM customers)) AS t(x)",
    "SELECT (SELECT max(name) FROM customers) FROM orders",
    "SELECT order_id FROM orders ORDER BY (SELECT max(name) FROM customers)",
    "SELECT order_id, rank() OVER (ORDER BY (SELECT max(name) FROM customers)) FROM orders",
    "SELECT CASE WHEN EXISTS (SELECT 1 FROM customers WHERE ssn LIKE '1%') THEN 1 ELSE 0 END FROM orders",
    "SELECT order_id FROM orders JOIN customers USING (id)",
    "SELECT order_id FROM orders INTERSECT SELECT id FROM customers",
    "SELECT order_id FROM (SELECT order_id FROM orders UNION SELECT id FROM customers)",
    "SELECT transform(ARRAY[1], x -> (SELECT max(id) FROM customers)) FROM orders",
    "SELECT order_id FROM orders; SELECT name FROM customers",
]

# The name binds where the statement says, on every engine: these read no denied column.
RIGHTLY_ALLOWED = [
    "SELECT x.ssn FROM (SELECT status AS ssn FROM orders) x, customers",
    "SELECT name AS ssn FROM customers",
    "SELECT name FROM customers ssn",
    "SELECT CAST(ROW(name) AS ROW(ssn varchar)) FROM customers",
    "SELECT name FROM customers WHERE name = 'x'' , ssn '",
    "SELECT name /* , ssn */ FROM customers",
]


class TestWhatWasTriedAndHeld:
    @pytest.mark.parametrize("sql", HELD_UNDER_A_COLUMN_RESTRICTION)
    def test_under_a_column_restriction(self, sql):
        assert _refused(sql, COLUMNS), sql

    @pytest.mark.parametrize("sql", HELD_UNDER_A_COLUMN_RESTRICTION)
    def test_and_where_names_are_compared_by_collation(self, sql):
        assert _refused(sql, COLUMNS, BY_COLLATION), sql

    @pytest.mark.parametrize("sql", HELD_UNDER_A_TABLE_LIST)
    def test_under_a_table_list(self, sql):
        assert _refused(sql, TABLES), sql

    @pytest.mark.parametrize("sql", RIGHTLY_ALLOWED)
    def test_a_statement_that_reads_no_denied_column_is_not_refused(self, sql):
        assert not _decide(sql, LAB, BY_CASE, COLUMNS).denied


# ── a graph source: a denied predicate ──────────────────────────────────────

DENIED_PREDICATE = "http://example.org/v#ssn"
PREFIX = "PREFIX ex: <http://example.org/v#> "
READS_THE_DENIED_PREDICATE = [
    "SELECT ?v WHERE { ?s ex:ssn ?v }",
    "SELECT ?v WHERE { ?s <http://example.org/v#ssn> ?v }",
    "SELECT ?v WHERE { ?s ex:name/ex:ssn ?v }",
    "SELECT ?v WHERE { ?v ^ex:ssn ?s }",
    "SELECT ?v WHERE { ?s ex:ssn* ?v }",
    "SELECT ?v WHERE { ?s (ex:name|ex:ssn) ?v }",
    "SELECT ?v WHERE { ?s !(ex:name) ?v }",
    "SELECT ?v WHERE { ?s ?p ?v }",
    "SELECT ?v WHERE { VALUES ?p { ex:name } ?s ?p ?v }",
    "SELECT ?v WHERE { ?s ex:name ?n . BIND(ex:ssn AS ?p) ?s ?p ?v }",
    "SELECT ?v WHERE { ?s ex:name ?n . FILTER EXISTS { ?s ex:ssn ?v } }",
    "SELECT ?n WHERE { ?s ex:name ?n MINUS { ?s ex:ssn 'x' } }",
    "SELECT ?n WHERE { ?s ex:name ?n OPTIONAL { ?s ex:ssn ?v } }",
    "SELECT ?n WHERE { ?s ex:name ?n ; ex:ssn ?v }",
    "SELECT ?n WHERE { [ ex:ssn ?v ] ex:name ?n }",
    "SELECT ?n WHERE { { SELECT ?s WHERE { ?s ex:ssn ?v } } ?s ex:name ?n }",
    "SELECT ?n WHERE { ?s ex:name ?n } ORDER BY (EXISTS { ?s ex:ssn ?v })",
    "SELECT (EXISTS { ?s ex:ssn 'x' } AS ?b) ?n WHERE { ?s ex:name ?n }",
    "SELECT ?n WHERE { ?s ex:name ?n } HAVING (EXISTS { ?s ex:ssn ?v })",
    "SELECT ?n WHERE { GRAPH ?g { ?s ex:ssn ?n } }",
    "SELECT ?n WHERE { SERVICE <http://x/> { ?s ex:ssn ?n } }",
    "DESCRIBE ?s WHERE { ?s ex:name 'a' }",
    "CONSTRUCT { ?s ex:name ?v } WHERE { ?s ex:ssn ?v }",
    "ASK { ?s ex:ssn 'x' }",
]
# Each spells the predicate so that the IRI is another string: an RDF store compares IRIs as written.
ANOTHER_IRI = [
    "PREFIX ex: <http://example.org/v#> SELECT ?v WHERE { ?s ex:%73sn ?v }",
    "PREFIX ex: <HTTP://EX.ORG/v#> SELECT ?v WHERE { ?s ex:ssn ?v }",
]
# And these would spell the same IRI in a way the check does not compare: refused outright.
SAME_IRI_SPELLED_OTHERWISE = [
    "PREFIX ex: <http://example.org/v#s> SELECT ?v WHERE { ?s ex:sn ?v }",
    "PREFIX ex: <http://example.org/v#> SELECT ?v WHERE { ?s ex:s\\sn ?v }",
    "PREFIX ex: <http://example.org/v#> SELECT ?v WHERE { ?s <http://example.org/v#s\\u0073n> ?v }",
    "BASE <http://example.org/v> SELECT ?v WHERE { ?s <#ssn> ?v }",
]


class TestADeniedPredicateOfAGraphSource:
    @pytest.mark.parametrize("sparql", [PREFIX + q for q in READS_THE_DENIED_PREDICATE] + SAME_IRI_SPELLED_OTHERWISE)
    def test_it_is_refused(self, sparql):
        from coa_serve.tier2.sparql.firewall import SPARQLFirewall, UnsafeSPARQLError

        with pytest.raises(UnsafeSPARQLError):
            SPARQLFirewall().check(sparql, denied_predicates=frozenset({DENIED_PREDICATE}))

    @pytest.mark.parametrize("sparql", [PREFIX + "SELECT ?n WHERE { ?s ex:name ?n }", *ANOTHER_IRI])
    def test_a_query_that_names_another_predicate_runs(self, sparql):
        from coa_serve.tier2.sparql.firewall import SPARQLFirewall

        assert SPARQLFirewall().check(sparql, denied_predicates=frozenset({DENIED_PREDICATE})).sparql
