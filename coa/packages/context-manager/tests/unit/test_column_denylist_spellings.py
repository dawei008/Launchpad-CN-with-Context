# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A denied column cannot be read under another spelling of its name.

The firewall decides from the text; the engine decides which column the text
names. Trino resolves ``ſsn`` (long s) and ``ıd`` (dotless i) to ``ssn`` and
``id``; MySQL and SQL Server compare names by a collation that can ignore width,
accents and trailing blanks; PostgreSQL cuts a name at 63 bytes. Lower-casing
the two sides reads each of those as another column.

What is pinned here (real firewall, real Cedar authorizer, every way to an
executor):

1. a spelling that folds to a denied column, or to a restricted table, is denied
   on every engine;
2. a name that is not plain is refused where the engine compares by collation,
   and when nobody said how the engine compares; it runs where the engine
   compares by case;
3. what a lower-cased comparison denies is denied (that reading is kept beside the fold);
4. each executor and each direct-engine adapter declares its comparison.
"""

from __future__ import annotations

import itertools
from unittest.mock import AsyncMock

import pytest
import sqlglot
from coa_serve.clients.athena import AthenaQueryExecutor
from coa_serve.clients.composite_executor import CompositeQueryExecutor
from coa_serve.clients.db_adapters import _ADAPTER_INSTANCES, get_adapter
from coa_serve.clients.redshift_data import RedshiftDataAPIExecutor
from coa_serve.clients.source_db import SourceDBQueryExecutor
from coa_serve.exceptions import AccessDeniedError
from coa_serve.tier2.cedar_authorizer import RealCedarAuthorizer
from coa_serve.tier2.identifier_rules import (
    MAX_COMPARABLE_BYTES,
    IdentifierComparison,
    fold_identifier,
    identifier_comparison_for,
    is_plain,
    strictest,
)
from coa_serve.tier2.sql_firewall import SQLFirewall

from .test_not_a_data_query import NS, _profile
from .test_restricted_statements_pass_the_allowlist import WAYS_IN, _Recorder

pytestmark = pytest.mark.unit

BY_CASE = IdentifierComparison.BY_CASE
BY_COLLATION = IdentifierComparison.BY_COLLATION
EVERY_RULE = pytest.mark.parametrize("rule", [None, BY_CASE, BY_COLLATION], ids=["not-told", "by-case", "by-collation"])

DENYLIST = {"customers": ["ssn", "income"]}


def _firewall() -> SQLFirewall:
    return SQLFirewall(cedar_authorizer=RealCedarAuthorizer(fail_open_no_roles=False))


def _grant(denylist: dict | None = None, **more) -> dict:
    return _profile("namespace-owner", columnDenylist=DENYLIST if denylist is None else denylist, **more)


def _evaluate(sql: str, grant: dict, rule: IdentifierComparison | None = None):
    if rule is None:
        return _firewall().evaluate(sql, grant, namespace=NS)
    return _firewall().evaluate(sql, grant, namespace=NS, identifier_comparison=rule)


# ── 1. Another spelling of a denied column, or of its table ─────────────────

# Each reads ``customers.ssn`` or ``customers.income`` on at least one engine.
SPELLED_COLUMNS = {
    "capital i with a dot": "SELECT İncome FROM customers",
    "dotless i": "SELECT ıncome FROM customers",
    "long s": "SELECT ſsn FROM customers",
    "sharp s": "SELECT ßn FROM customers",
    "full width": "SELECT ｓｓｎ FROM customers",
    "full width, upper case": "SELECT ＳＳＮ FROM customers",
    "trailing blank": 'SELECT "ssn " FROM customers',
    "leading blank": 'SELECT " ssn" FROM customers',
    "ideographic blank": 'SELECT "ssn　" FROM customers',
    "zero-width space": 'SELECT "ssn​" FROM customers',
    "soft hyphen": 'SELECT "s­sn" FROM customers',
    "combining accent": 'SELECT "ssń" FROM customers',
    "accented letter": "SELECT ssń FROM customers",
    "through an alias": "SELECT c.ｓｓｎ FROM customers c",
    "in a filter": "SELECT id FROM customers WHERE ｓｓｎ = '1'",
    "in a sort key": "SELECT id FROM customers ORDER BY ſsn",
    "in a join condition": "SELECT o.id FROM orders o JOIN customers c ON o.k = c.ıncome",
    "in USING": "SELECT c.id FROM customers c JOIN lookup l USING (ｓｓｎ)",
    "as the first part of a field": "SELECT ｓｓｎ.area FROM customers",
    "inside a call": "SELECT max(ſsn) FROM customers",
    "inside a derived table": "SELECT x.v FROM (SELECT ｓｓｎ AS v FROM customers) x",
}

# Each reads the table ``customers`` where the engine compares table names as it does columns.
SPELLED_TABLES = {
    "full width": "SELECT ssn FROM ｃustomers",
    "long s": "SELECT ssn FROM cuſtomerſ",
    "trailing blank": 'SELECT ssn FROM "customers "',
    "zero-width space": 'SELECT ssn FROM "customers​"',
    "accented letter": "SELECT ssn FROM cústomers",
    "with a star": "SELECT * FROM ｃustomers",
    "whole row": "SELECT to_json(c) FROM ｃustomers c",
}


class TestAnotherSpellingOfADeniedColumn:
    @EVERY_RULE
    @pytest.mark.parametrize("spelling", sorted(SPELLED_COLUMNS))
    def test_a_column_spelled_another_way_is_denied(self, spelling, rule):
        result = _evaluate(SPELLED_COLUMNS[spelling], _grant(), rule)

        assert result.denied, f"{spelling}: the statement was let through"
        assert result.not_a_data_query is None  # an access denial: it ends the request

    @EVERY_RULE
    @pytest.mark.parametrize("spelling", sorted(SPELLED_TABLES))
    def test_a_restricted_table_spelled_another_way_is_still_restricted(self, spelling, rule):
        result = _evaluate(SPELLED_TABLES[spelling], _grant(), rule)

        assert result.denied, f"{spelling}: the statement was let through"

    @EVERY_RULE
    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT ssn FROM ｃrm_db.customers",
            'SELECT ssn FROM "crm_db ".customers',
            "SELECT ssn FROM crm_db.ｃustomers",
            "SELECT ｓｓｎ FROM crm_db.customers",
            "SELECT ｓｓｎ FROM customers",
        ],
    )
    def test_a_database_qualified_key_is_matched_the_same_way(self, sql, rule):
        assert _evaluate(sql, _grant({"crm_db.customers": ["ssn"]}), rule).denied

    @EVERY_RULE
    def test_another_database_is_still_another_table(self, rule):
        """The fold widens what a key covers by spelling only: ``sales_db`` is not ``crm_db``."""
        result = _evaluate("SELECT ssn FROM sales_db.customers", _grant({"crm_db.customers": ["ssn"]}), rule)

        assert not result.denied

    @EVERY_RULE
    def test_a_metadata_table_spelled_another_way_is_denied(self, rule):
        grant = _grant({"customers": ["ssn"]}, tableAllowlist=["customers", "customers＄files", "customers$files"])

        assert _evaluate('SELECT * FROM "customers＄files"', grant, rule).denied

    @EVERY_RULE
    def test_a_row_function_spelled_another_way_is_denied(self, rule):
        assert _evaluate("SELECT c.ｔo_json FROM customers c", _grant(), rule).denied

    @EVERY_RULE
    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT name FROM customers",
            "SELECT c.name, c.city FROM customers c WHERE c.id = 7",
            "SELECT 姓名 FROM customers",
            "SELECT ssn FROM orders",
            "SELECT count(*) FROM customers",
        ],
    )
    def test_an_ordinary_statement_still_runs(self, sql, rule):
        assert not _evaluate(sql, _grant(), rule).denied

    def test_a_grant_without_a_column_restriction_is_not_judged_by_spelling(self):
        """Nothing changes for a caller without a ``columnDenylist``, whatever the engine."""
        for grant in (_profile("namespace-owner"), _profile("namespace-owner", tableAllowlist=["customers"])):
            for sql in (*SPELLED_COLUMNS.values(), 'SELECT "unit price" FROM customers'):
                if "orders" in sql or "lookup" in sql:
                    continue
                assert not _firewall().evaluate(sql, grant, namespace=NS).denied, sql


# ── 2. A name that cannot be told apart ─────────────────────────────────────

# Not a denied column under any fold, and not plain: a collation may read it as one.
UNCLEAR = {
    "blank inside": 'SELECT "unit price" FROM customers',
    "letter with a stroke": "SELECT ørsted FROM customers",
    "ligature letter": "SELECT æon FROM customers",
    "another script": "SELECT имя FROM customers",
    "accent on another name": "SELECT prénom FROM customers",
    "punctuation": 'SELECT "items[]" FROM customers',
    "dollar sign": 'SELECT "unit$price" FROM customers',
    "a character old collations have no weight for": 'SELECT "name\U0001d4d0" FROM customers',
    "an ideograph added after Unicode 1.1": "SELECT 㐀 FROM customers",
    "kana": "SELECT なまえ FROM customers",
    "table with a hyphen": 'SELECT id FROM "orders-2024"',
    "table with a blank inside": 'SELECT id FROM "order lines"',
    "database in another script": "SELECT id FROM склад.orders",
}


class TestANameThatCannotBeToldApart:
    @pytest.mark.parametrize("case", sorted(UNCLEAR))
    def test_it_is_refused_where_names_are_compared_by_collation(self, case):
        result = _evaluate(UNCLEAR[case], _grant(), BY_COLLATION)

        assert result.denied
        assert "collation" in (result.reason or "")
        assert result.not_a_data_query is None

    @pytest.mark.parametrize("case", sorted(UNCLEAR))
    def test_it_is_refused_when_nobody_said_how_the_engine_compares(self, case):
        assert _evaluate(UNCLEAR[case], _grant()).denied

    @pytest.mark.parametrize("case", sorted(UNCLEAR))
    def test_it_runs_where_names_are_compared_by_case(self, case):
        assert not _evaluate(UNCLEAR[case], _grant(), BY_CASE).denied

    def test_a_name_defined_in_the_statement_is_not_a_reference(self):
        """An output alias is what the writer calls a column, not a column it reads."""
        sql = 'SELECT sum(amount) AS "总金额（元）", region AS "地区 / 省" FROM orders GROUP BY region'

        assert not _evaluate(sql, _grant(), BY_COLLATION).denied

    def test_an_unclear_column_beside_no_restricted_table_runs(self):
        """``orders`` is plainly not ``customers``: none of its columns is a denied one."""
        assert not _evaluate('SELECT "unit price" FROM orders', _grant(), BY_COLLATION).denied

    @pytest.mark.parametrize("name", ["prix ø", "ss n", "имя"])
    def test_a_denied_name_that_is_not_plain_closes_its_table_to_collation_engines(self, name):
        grant = _grant({"customers": [name]})

        assert _evaluate("SELECT city FROM customers", grant, BY_COLLATION).denied
        assert not _evaluate("SELECT city FROM customers", grant, BY_CASE).denied
        assert not _evaluate("SELECT city FROM orders", grant, BY_COLLATION).denied

    def test_a_key_that_is_not_plain_closes_every_table_to_collation_engines(self):
        grant = _grant({"客户（新）": ["ssn"]})

        assert _evaluate("SELECT city FROM orders", grant, BY_COLLATION).denied
        assert not _evaluate("SELECT city FROM orders", grant, BY_CASE).denied

    @EVERY_RULE
    def test_a_name_longer_than_postgresql_keeps_is_refused(self, rule):
        """PostgreSQL reads the first 63 bytes: 64 bytes can name a denied column of 63."""
        denied = "s" * MAX_COMPARABLE_BYTES
        grant = _grant({"customers": [denied]})

        assert _evaluate(f"SELECT {denied}x FROM customers", grant, rule).denied
        assert _evaluate(f"SELECT id FROM {'t' * (MAX_COMPARABLE_BYTES + 1)}", grant, rule).denied
        assert not _evaluate(f"SELECT {'c' * MAX_COMPARABLE_BYTES} FROM customers", grant, rule).denied


# ── 3. What a lower-cased comparison denies is denied ───────────────────────

_EDGE = ["", " ", '"', "`", "[", "]", "$", "."]
_NAMES = ["ssn", "SSN", "Σσς", "ΑΣ", "ssn ", "items[]", "[ssn]", "a.b", "İd", "ｓｓｎ", "ſsn"]


def _lower_cased_reading_denies(entry: str, written: str) -> bool:
    """The plain comparison: lower-cased, entry also stripped."""
    lowered = written.lower()
    return lowered == entry.lower() or lowered == entry.lower().strip().strip('"`[]')


class TestTheLowerCasedReadingIsKept:
    @pytest.mark.parametrize("rule", [BY_CASE, BY_COLLATION])
    def test_an_entry_the_lower_cased_comparison_matches_denies(self, rule):
        firewall = _firewall()
        checked = 0
        for name, before, after in itertools.product(_NAMES, _EDGE, _EDGE):
            entry = f"{before}{name}{after}"
            for written in {name, entry, entry.upper(), entry.lower()}:
                if not written or '"' in written or not _lower_cased_reading_denies(entry, written):
                    continue
                quoted = '"' + written + '"'
                result = firewall.evaluate(
                    f"SELECT {quoted} FROM customers",
                    _grant({"customers": [entry]}),
                    namespace=NS,
                    identifier_comparison=rule,
                )
                checked += 1
                assert result.denied, f"entry {entry!r} no longer denies {written!r}"
        assert checked > 500

    @pytest.mark.parametrize("rule", [BY_CASE, BY_COLLATION])
    def test_an_entry_spelled_like_the_reference_denies_it(self, rule):
        """Whatever the spelling: a grant that names a column the way a statement does denies the statement."""
        firewall = _firewall()
        spellings = ["ssn", "İncome", "ｓｓｎ", "ssn ", "ſsn", "unit price", "ørsted", "имя", "㐀", "a$b", "客户（新）"]
        for written in spellings:
            result = firewall.evaluate(
                f'SELECT "{written}" FROM customers',
                _grant({"customers": [written]}),
                namespace=NS,
                identifier_comparison=rule,
            )
            assert result.denied, written


# ── 4. The fold itself ──────────────────────────────────────────────────────


class TestTheFold:
    def test_every_case_form_of_a_character_folds_to_one_name(self):
        """Wider than Java's ``equalsIgnoreCase`` (Trino) and than any lower-casing: checked over all of Unicode."""
        for code_point in range(0x110000):
            ch = chr(code_point)
            if 0xD800 <= code_point <= 0xDFFF:
                continue
            base = fold_identifier(f"a{ch}b")
            assert fold_identifier(base) == base, hex(code_point)
            for form in (ch.upper(), ch.lower(), ch.title(), ch.casefold(), ch.swapcase()):
                assert fold_identifier(f"a{form}b") == base, hex(code_point)

    @pytest.mark.parametrize(
        ("written", "folded"),
        [
            ("İncome", "income"),
            ("ıncome", "income"),
            ("ſsn", "ssn"),
            ("ｓｓｎ", "ssn"),
            ("Straße", "strasse"),
            (" ssn　", "ssn"),
            ("s​sn", "ssn"),
            ("ﬁle", "file"),
            ("col²", "col2"),
            ("ΑΣ", "ασ"),
            ("客户", "客户"),
        ],
    )
    def test_what_a_name_folds_to(self, written, folded):
        assert fold_identifier(written) == folded

    @pytest.mark.parametrize("name", ["ssn", "SSN", "order_id", "t1", "客户", "客户_id"])
    def test_plain_names(self, name):
        assert is_plain(name)

    @pytest.mark.parametrize(
        "name", ["", "ｓｓｎ", "ssn ", "prénom", "a b", "a-b", "a$b", "ørsted", "имя", "㐀", "name\U0001d4d0", "s" * 64]
    )
    def test_names_that_are_not_plain(self, name):
        assert not is_plain(name)

    def test_the_strictest_rule_wins_and_no_answer_is_strict(self):
        assert strictest([BY_CASE, BY_CASE]) is BY_CASE
        assert strictest([BY_CASE, BY_COLLATION]) is BY_COLLATION
        assert strictest([BY_CASE, "by_case"]) is BY_COLLATION  # not a declared rule
        assert strictest([]) is BY_COLLATION


# ── 5. Who declares how its engine compares ─────────────────────────────────


class TestEveryEngineDeclaresItsComparison:
    def test_each_direct_adapter_declares_it_itself(self):
        """Not inherited: Redshift is a PostgreSQL adapter by code and its own engine by behaviour."""
        for adapter in _ADAPTER_INSTANCES:
            declared = type(adapter).__dict__.get("identifier_comparison")
            assert isinstance(declared, IdentifierComparison), type(adapter).__name__

    def test_what_each_engine_declares(self):
        declared = {adapter.engine_type: adapter.identifier_comparison for adapter in _ADAPTER_INSTANCES}

        assert declared == {
            "POSTGRESQL": BY_CASE,
            # Run on Redshift Serverless (case R1 of the interface document); a provisioned
            # cluster was not, so the strict rule stays.
            "REDSHIFT": BY_COLLATION,
            "MYSQL": BY_COLLATION,
            "SQLSERVER": BY_COLLATION,
        }
        assert AthenaQueryExecutor.identifier_comparison is BY_CASE
        assert RedshiftDataAPIExecutor.identifier_comparison is BY_COLLATION

    def test_an_unknown_engine_token_is_not_read_as_the_postgresql_rule(self):
        """``get_adapter`` falls back to PostgreSQL for the driver; the comparison rule does not follow it."""
        assert get_adapter("ORACLE").engine_type == "POSTGRESQL"
        assert SourceDBQueryExecutor.comparison_of_engine("ORACLE") is BY_COLLATION
        assert SourceDBQueryExecutor.comparison_of_engine("postgresql") is BY_CASE
        assert SourceDBQueryExecutor.comparison_of_engine("") is BY_CASE  # a record without the engine key


def _composite(sources: list[dict] | None | Exception, *, direct: bool = True, redshift: bool = False):
    registry = AsyncMock()
    if isinstance(sources, Exception):
        registry.database_sources.side_effect = sources
    else:
        registry.database_sources.return_value = sources
    registry.parse_configuration = lambda item: item.get("configuration") or {}
    return CompositeQueryExecutor(
        athena_executor=AsyncMock(spec=AthenaQueryExecutor),
        source_db_executor=AsyncMock(spec=SourceDBQueryExecutor) if direct else None,
        sources_registry=registry,
        redshift_executor=AsyncMock(spec=RedshiftDataAPIExecutor) if redshift else None,
    )


def _source(engine: str | None, query_engine: str = "JDBC") -> dict:
    configuration = {"engine": engine} if engine else {}
    return {"sourceId": f"ds-{engine}", "queryEngine": query_engine, "configuration": configuration}


class TestTheRouterAnswersForItsNamespace:
    @pytest.mark.parametrize(
        ("sources", "rule"),
        [
            ([], BY_CASE),
            ([_source("POSTGRESQL")], BY_CASE),
            ([_source(None)], BY_CASE),
            ([_source("MYSQL", "ATHENA")], BY_CASE),  # through Athena federation: Athena resolves the name
            ([_source("MYSQL")], BY_COLLATION),
            ([_source("SQLSERVER")], BY_COLLATION),
            ([_source("REDSHIFT")], BY_COLLATION),
            ([_source("POSTGRESQL"), _source("MYSQL")], BY_COLLATION),
            ([_source("ORACLE")], BY_COLLATION),
            (None, BY_COLLATION),  # the registry could not list the sources
            (RuntimeError("throttled"), BY_COLLATION),
        ],
    )
    async def test_the_strictest_engine_a_statement_can_reach(self, sources, rule):
        assert await _composite(sources).identifier_comparison(NS) is rule

    async def test_without_a_direct_executor_only_athena_can_be_reached(self):
        assert await _composite([_source("MYSQL")], direct=False).identifier_comparison(NS) is BY_CASE

    async def test_a_redshift_route_makes_it_strict(self):
        composite = _composite([_source(None, "REDSHIFT")], direct=False, redshift=True)

        assert await composite.identifier_comparison(NS) is BY_COLLATION

    async def test_the_rule_is_asked_only_for_a_restricted_grant(self):
        """A table list is judged by it too: its references are matched with the registered names."""
        executor = AsyncMock()
        executor.identifier_comparison.return_value = BY_CASE

        assert await identifier_comparison_for(executor, NS, _profile("namespace-owner")) is None
        executor.identifier_comparison.assert_not_called()
        assert (
            await identifier_comparison_for(executor, NS, _profile("namespace-owner", tableAllowlist=["t"])) is BY_CASE
        )

    async def test_an_executor_that_does_not_say_is_strict(self):
        grant = _grant()
        silent = object()
        says_nonsense = AsyncMock()
        fails = AsyncMock()
        fails.identifier_comparison.side_effect = RuntimeError("down")
        by_case = AsyncMock()
        by_case.identifier_comparison.return_value = BY_CASE

        assert await identifier_comparison_for(silent, NS, grant) is BY_COLLATION
        assert await identifier_comparison_for(says_nonsense, NS, grant) is BY_COLLATION
        assert await identifier_comparison_for(fails, NS, grant) is BY_COLLATION
        assert await identifier_comparison_for(None, NS, grant) is BY_COLLATION
        assert await identifier_comparison_for(by_case, NS, grant) is BY_CASE


# ── 6. Every way to an executor ─────────────────────────────────────────────

EACH_WAY_IN = pytest.mark.parametrize("way", sorted(WAYS_IN))

SPELLED = "SELECT id, ｓｓｎ AS m FROM customers"
UNCLEAR_SQL = 'SELECT id, "unit price" AS m FROM customers'


def _recorder(rule: object = "not-declared") -> _Recorder:
    recorder = _Recorder()
    if rule != "not-declared":
        recorder.executor.identifier_comparison = AsyncMock(return_value=rule)
    return recorder


class TestEveryWayToAnExecutor:
    @EACH_WAY_IN
    @pytest.mark.parametrize("rule", ["not-declared", BY_CASE, BY_COLLATION], ids=str)
    async def test_another_spelling_of_a_denied_column_never_reaches_the_executor(self, way, rule):
        recorder = _recorder(rule)

        with pytest.raises(AccessDeniedError):
            await WAYS_IN[way](recorder, SPELLED, _grant())

        assert recorder.executed() == []

    @EACH_WAY_IN
    @pytest.mark.parametrize("rule", ["not-declared", BY_COLLATION], ids=str)
    async def test_an_unclear_name_never_reaches_a_collation_engine(self, way, rule):
        recorder = _recorder(rule)

        with pytest.raises(AccessDeniedError):
            await WAYS_IN[way](recorder, UNCLEAR_SQL, _grant())

        assert recorder.executed() == []

    @EACH_WAY_IN
    async def test_an_unclear_name_runs_where_the_engine_compares_by_case(self, way):
        recorder = _recorder(BY_CASE)

        await WAYS_IN[way](recorder, UNCLEAR_SQL, _grant())

        recorder.assert_every_execution_was_authorized_under_the_restriction()

    @EACH_WAY_IN
    async def test_without_a_column_restriction_the_spelled_statement_runs(self, way):
        """The contrast: what stops it above is the grant, and the engine is not asked."""
        recorder = _recorder()

        await WAYS_IN[way](recorder, SPELLED, _profile("namespace-owner"))

        assert recorder.executed()
        recorder.executor.identifier_comparison.assert_not_called()


class TestWhyTheTextMatters:
    @pytest.mark.parametrize("engine", ["mysql", "tsql", "postgres", "redshift"])
    @pytest.mark.parametrize("sql", ["SELECT İncome FROM customers", "SELECT ｓｓｎ FROM customers"])
    def test_the_router_writes_the_spelling_to_the_engine_unchanged(self, engine, sql):
        """Nothing between the firewall and the engine normalizes a name: what is let through is what is read."""
        written = sqlglot.transpile(sql, read="trino", write=engine, identify=False)[0]

        assert sql.split()[1] in written
