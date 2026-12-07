# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Unit tests for the JDBC engine dialects."""

from __future__ import annotations

import logging
import sys
from unittest.mock import MagicMock, patch

import pytest
from coa_sources.database.connectors.dialects import (
    DISCOVERY_ENGINES,
    InformationSchemaDialect,
    MySqlDialect,
    OracleDialect,
    PostgresDialect,
    RedshiftDialect,
    SnowflakeDialect,
    SqlServerDialect,
    get_dialect,
)


class _Cursor:
    """Mock DB-API cursor that returns canned rows based on the executed SQL.

    ``describer`` is optional and only used by dialects that read results by
    column name via ``cursor.description`` (e.g. Snowflake's SHOW-command
    constraint discovery). When supplied, it maps ``sql.lower()`` to the list of
    output column names, which is exposed as a DB-API ``description`` (7-tuples
    per column, name first). When omitted, ``description`` stays ``None`` so
    positional-row consumers are unaffected.
    """

    def __init__(self, responder, describer=None):
        self._responder = responder
        self._describer = describer
        self.calls: list[tuple[str, tuple]] = []
        self._rows: list = []
        self.description = None

    def execute(self, sql, params=()):
        self.calls.append((sql, params))
        self._rows = self._responder(sql.lower(), params)
        if self._describer is not None:
            names = self._describer(sql.lower())
            self.description = [(n, None, None, None, None, None, None) for n in names] if names is not None else None

    def fetchall(self):
        return self._rows

    def close(self):
        pass


class _Conn:
    def __init__(self, responder, describer=None):
        self.cursor_obj = _Cursor(responder, describer)

    def cursor(self):
        return self.cursor_obj


@pytest.mark.unit
class TestRegistry:
    def test_enabled_engines_resolve(self):
        for engine, cls in [
            ("POSTGRESQL", PostgresDialect),
            ("REDSHIFT", RedshiftDialect),
            ("MYSQL", MySqlDialect),
            ("SQLSERVER", SqlServerDialect),
        ]:
            assert isinstance(get_dialect(engine), cls)

    def test_snowflake_resolves(self):
        assert isinstance(get_dialect("SNOWFLAKE"), SnowflakeDialect)
        assert isinstance(get_dialect("snowflake"), SnowflakeDialect)

    def test_oracle_resolves(self):
        assert isinstance(get_dialect("ORACLE"), OracleDialect)
        assert isinstance(get_dialect("oracle"), OracleDialect)

    def test_dialect_engine_sets(self):
        assert SnowflakeDialect().engines == {"SNOWFLAKE"}
        assert OracleDialect().engines == {"ORACLE"}

    def test_redshift_resolves_to_dedicated_dialect_not_plain_postgres(self):
        # RedshiftDialect subclasses PostgresDialect but POSTGRESQL must NOT
        # resolve to the Redshift dialect.
        assert type(get_dialect("REDSHIFT")) is RedshiftDialect
        assert type(get_dialect("POSTGRESQL")) is PostgresDialect

    def test_case_insensitive_and_unknown(self):
        assert isinstance(get_dialect("postgresql"), PostgresDialect)
        assert get_dialect("DB2") is None
        assert get_dialect(None) is None

    def test_discovery_engines_set(self):
        assert {"POSTGRESQL", "REDSHIFT", "MYSQL", "SQLSERVER", "ORACLE", "SNOWFLAKE"} == DISCOVERY_ENGINES


@pytest.mark.unit
class TestRedshiftDialect:
    """Redshift lists schemas from pg_namespace, not information_schema.schemata
    (which returns no rows on Redshift)."""

    def test_list_schemas_uses_pg_namespace(self):
        captured: list[str] = []

        def responder(sql, p):
            captured.append(sql)
            if "pg_catalog.pg_namespace" in sql:
                return [("public",), ("analytics",), ("pg_catalog",)]
            return []

        schemas = RedshiftDialect().list_schemas(_Conn(responder))
        assert schemas == ["public", "analytics", "pg_catalog"]
        # Must NOT have queried information_schema.schemata.
        assert all("information_schema.schemata" not in s for s in captured)
        assert any("pg_catalog.pg_namespace" in s for s in captured)

    def test_default_port_and_system_schema_pattern(self):
        d = RedshiftDialect()
        assert d.default_port == 5439
        # Redshift-internal schemas are excluded; user schemas are not.
        import re

        pat = re.compile(d.system_schema_pattern)
        for sys_schema in ("pg_catalog", "pg_internal", "pg_auto_copy", "catalog_history", "information_schema"):
            assert pat.match(sys_schema), sys_schema
        assert not pat.match("public")
        assert not pat.match("analytics")

    def test_fetch_columns_recovers_late_binding_view(self):
        """A late-binding view returns nothing from information_schema.columns and
        must be recovered via pg_get_late_binding_view_cols(), marked nullable."""

        def responder(sql, p):
            if "information_schema.columns" in sql:
                # Normal table resolves; the late-binding view returns no rows.
                return [
                    ("orders", "id", "integer", "NO"),
                    ("orders", "amount", "numeric", "YES"),
                ]
            if "pg_get_late_binding_view_cols" in sql:
                return [
                    ("orders__daily", "day", "date"),
                    ("orders__daily", "total", "numeric(18,2)"),
                ]
            return []

        conn = _Conn(responder)
        rows = RedshiftDialect().fetch_columns(conn, "public", ["orders", "orders__daily"])

        # Normal table unchanged, with real nullability.
        assert ("orders", "id", "integer", False) in rows
        assert ("orders", "amount", "numeric", True) in rows
        # Late-binding view recovered, data types preserved, defaulted nullable.
        assert ("orders__daily", "day", "date", True) in rows
        assert ("orders__daily", "total", "numeric(18,2)", True) in rows
        assert len(rows) == 4

        # The fallback must be scoped to the missing table only.
        late_calls = [(s, pr) for (s, pr) in conn.cursor_obj.calls if "pg_get_late_binding_view_cols" in s]
        assert len(late_calls) == 1
        assert "orders__daily" in late_calls[0][1]
        assert "orders" not in late_calls[0][1]

    def test_fetch_columns_no_fallback_when_all_covered(self):
        """The late-binding scan (a full-catalog function) must NOT run when
        information_schema already answered for every requested table."""

        def responder(sql, p):
            if "information_schema.columns" in sql:
                return [("orders", "id", "integer", "NO")]
            if "pg_get_late_binding_view_cols" in sql:
                raise AssertionError("late-binding fallback ran despite full information_schema coverage")
            return []

        conn = _Conn(responder)
        rows = RedshiftDialect().fetch_columns(conn, "public", ["orders"])
        assert rows == [("orders", "id", "integer", False)]
        assert all("pg_get_late_binding_view_cols" not in s for (s, _p) in conn.cursor_obj.calls)


@pytest.mark.unit
class TestInformationSchemaDialect:
    def _dialect(self):
        return InformationSchemaDialect()

    def test_list_schemas(self):
        conn = _Conn(lambda sql, p: [("public",), ("analytics",)] if "schemata" in sql else [])
        assert self._dialect().list_schemas(conn) == ["public", "analytics"]

    def test_list_tables_filters_to_base_and_view(self):
        conn = _Conn(lambda sql, p: [("t1",), ("v1",)] if "information_schema.tables" in sql else [])
        assert self._dialect().list_tables(conn, "public") == ["t1", "v1"]
        sql, params = conn.cursor_obj.calls[0]
        assert "'BASE TABLE', 'VIEW'" in sql and params == ("public",)

    def test_fetch_columns_normalizes_nullability_and_builds_placeholders(self):
        rows = [("t", "a", "bigint", "NO"), ("t", "b", "text", "YES")]
        conn = _Conn(lambda sql, p: rows if "information_schema.columns" in sql else [])
        out = self._dialect().fetch_columns(conn, "public", ["t", "u"])
        assert out == [("t", "a", "bigint", False), ("t", "b", "text", True)]
        sql, params = conn.cursor_obj.calls[0]
        # one %s per table in the IN clause, plus the schema bind
        assert sql.count("%s") == 3 and params == ("public", "t", "u")

    def test_fetch_columns_empty_tables_no_query(self):
        conn = _Conn(lambda sql, p: [])
        assert self._dialect().fetch_columns(conn, "public", []) == []
        assert conn.cursor_obj.calls == []

    def test_reads_no_keys_itself(self):
        """No engine can use ANSI key views (see the module docstring): each has statements of its own.

        Without them a dialect reads no keys and runs no statement, rather than
        one that fails on the engine.
        """
        conn = _Conn(lambda sql, p: [("orders", "id")])
        assert self._dialect().fetch_constraint_details(conn, "public", ["orders"]) == ({}, {}, {})
        assert conn.cursor_obj.calls == []

    @pytest.mark.parametrize(
        "dialect", [PostgresDialect(), RedshiftDialect(), MySqlDialect(), SqlServerDialect(), SnowflakeDialect()]
    )
    def test_every_engine_of_the_family_has_its_own_key_statements(self, dialect):
        own = type(dialect).__mro__[: type(dialect).__mro__.index(InformationSchemaDialect)]
        assert any("fetch_primary_keys" in vars(cls) for cls in own)
        assert any("fetch_foreign_keys" in vars(cls) for cls in own)


def _read_only_postgres(pk_rows, fk_rows):
    """A PostgreSQL stand-in as a login with only SELECT sees it.

    ``information_schema.table_constraints`` and ``referential_constraints`` list a
    table's constraints only to its owner or to a role with a privilege other than
    SELECT, so they answer with no rows; ``pg_constraint`` answers with the keys.
    """

    def responder(sql, p):
        if "information_schema" in sql:
            return []
        if "pg_constraint" in sql and "contype = 'p'" in sql:
            return pk_rows
        if "pg_constraint" in sql and "contype = 'f'" in sql:
            return fk_rows
        return []

    return _Conn(responder)


@pytest.mark.unit
class TestPostgresConstraints:
    """Keys come from pg_constraint, which a login with only SELECT can read."""

    def test_read_only_login_gets_the_declared_keys(self):
        conn = _read_only_postgres(
            pk_rows=[("customers", "id"), ("orders", "id")],
            fk_rows=[("orders", "customer_id", "sales", "customers", "id")],
        )
        pk, fk = PostgresDialect().fetch_constraints(conn, "sales", ["customers", "orders"])
        assert pk == {"customers": ["id"], "orders": ["id"]}
        assert fk == {"orders": [("customer_id", "customers", "id")]}
        statements = [sql.lower() for sql, _ in conn.cursor_obj.calls]
        assert statements and all("information_schema" not in sql for sql in statements)
        assert all(params == ("sales", "customers", "orders") for _, params in conn.cursor_obj.calls)

    def test_the_discovery_entry_point_reads_the_same_statements(self):
        # JdbcConnector calls fetch_constraint_details, not fetch_constraints.
        conn = _read_only_postgres(pk_rows=[("orders", "id")], fk_rows=[])
        assert PostgresDialect().fetch_constraint_details(conn, "sales", ["orders"]) == ({"orders": ["id"]}, {}, {})

    def test_key_columns_keep_the_order_of_the_key_not_of_the_table(self):
        # The statements return rows in key order (unnest ... WITH ORDINALITY); a
        # composite key pairs each column with the referenced column at its position.
        conn = _read_only_postgres(
            pk_rows=[("products", "region"), ("products", "sku")],
            fk_rows=[
                ("orders", "region", "sales", "products", "region"),
                ("orders", "sku", "sales", "products", "sku"),
            ],
        )
        pk, fk = PostgresDialect().fetch_constraints(conn, "sales", ["orders", "products"])
        assert pk == {"products": ["region", "sku"]}
        assert fk == {"orders": [("region", "products", "region"), ("sku", "products", "sku")]}
        pk_sql, fk_sql = (sql.lower() for sql, _ in conn.cursor_obj.calls)
        assert "unnest(con.conkey) with ordinality" in pk_sql and "order by c.relname, k.pos" in pk_sql
        assert "unnest(con.conkey, con.confkey) with ordinality" in fk_sql
        # Pairing through "= ANY(conkey)" on both sides is an N x N product for a composite key.
        assert "any(" not in pk_sql and "any(" not in fk_sql

    def test_per_partition_copies_of_a_key_to_a_partitioned_table_are_left_out(self):
        conn = _read_only_postgres(pk_rows=[], fk_rows=[])
        PostgresDialect().fetch_constraints(conn, "sales", ["orders"])
        fk_sql = conn.cursor_obj.calls[1][0].lower()
        assert "parent.oid = con.conparentid and parent.conrelid = con.conrelid" in " ".join(fk_sql.split())

    def test_target_in_another_schema_is_schema_qualified(self):
        conn = _read_only_postgres(pk_rows=[], fk_rows=[("orders", "ship_region", "refdata", "regions", "code")])
        pk, fk, dropped = PostgresDialect().fetch_constraint_details(conn, "sales", ["orders"])
        assert fk == {"orders": [("ship_region", "refdata.regions", "code")]}
        assert dropped == {}

    def test_target_in_another_schema_named_like_a_scanned_table_is_dropped_and_recorded(self, caplog):
        conn = _read_only_postgres(
            pk_rows=[],
            fk_rows=[
                ("orders", "customer_id", "sales", "customers", "id"),
                ("orders", "legacy_customer_id", "archive", "Customers", "id"),
            ],
        )
        with caplog.at_level(logging.WARNING):
            pk, fk, dropped = PostgresDialect().fetch_constraint_details(conn, "sales", ["customers", "orders"])
        assert fk == {"orders": [("customer_id", "customers", "id")]}
        assert dropped == {"orders": {"legacy_customer_id": "archive.Customers"}}
        assert any(r.message == "fk_dropped_target_name_shadowed_by_scanned_schema" for r in caplog.records)

    def test_empty_tables_no_query(self):
        conn = _Conn(lambda sql, p: [])
        assert PostgresDialect().fetch_constraint_details(conn, "sales", []) == ({}, {}, {})
        assert conn.cursor_obj.calls == []

    def test_redshift_keeps_its_own_statements(self):
        # Redshift has neither unnest(...) WITH ORDINALITY nor conparentid.
        conn = _read_only_postgres(
            pk_rows=[("orders", "id", 1, [1])],
            fk_rows=[("orders", "orders_customer_id_fkey", "customer_id", 2, [2], "customers", "id", 1, [1])],
        )
        assert RedshiftDialect().fetch_constraint_details(conn, "public", ["orders"]) == (
            {"orders": ["id"]},
            {"orders": [("customer_id", "customers", "id")]},
            {},
        )
        statements = " ".join(sql.lower() for sql, _ in conn.cursor_obj.calls)
        assert "unnest" not in statements and "conparentid" not in statements


def _redshift_fk_rows(table, constraint, columns, conkey, target, target_columns, confkey):
    """What Redshift's statement returns for one foreign key: every referencing column beside every referenced one.

    ``columns`` / ``target_columns`` map a column number to its name.
    """
    own = [int(n) for n in (conkey.strip("{}").split(",") if isinstance(conkey, str) else conkey)]
    referenced = [int(n) for n in (confkey.strip("{}").split(",") if isinstance(confkey, str) else confkey)]
    return [
        (table, constraint, columns[a], a, conkey, target, target_columns[b], b, confkey)
        for a in sorted(own)
        for b in sorted(referenced)
    ]


@pytest.mark.unit
class TestRedshiftConstraints:
    """``= ANY(conkey)`` joins a key's columns without their order; the order is taken from the arrays."""

    def test_a_composite_foreign_key_is_paired_by_position_not_as_a_product(self):
        # child(id, a, b) FOREIGN KEY (a, b) REFERENCES parent(a, b): the engine returns 4 rows.
        rows = _redshift_fk_rows("child", "child_a_fkey", {2: "a", 3: "b"}, [2, 3], "parent", {1: "a", 2: "b"}, [1, 2])
        assert len(rows) == 4
        conn = _read_only_postgres(pk_rows=[], fk_rows=rows)
        fk, dropped = RedshiftDialect().fetch_foreign_keys(conn, "public", ["child"])
        assert fk == {"child": [("a", "parent", "a"), ("b", "parent", "b")]}
        assert dropped == {}

    def test_a_key_declared_in_another_order_than_the_columns(self):
        # orders(…, region=3, sku=4) FOREIGN KEY (region, sku) REFERENCES products(sku=1, region=2) (region, sku)
        rows = _redshift_fk_rows(
            "orders", "orders_fk", {3: "region", 4: "sku"}, [3, 4], "products", {1: "sku", 2: "region"}, [2, 1]
        )
        conn = _read_only_postgres(
            pk_rows=[("products", "sku", 1, [2, 1]), ("products", "region", 2, [2, 1])], fk_rows=rows
        )
        pk, fk = RedshiftDialect().fetch_constraints(conn, "public", ["orders", "products"])
        assert pk == {"products": ["region", "sku"]}
        assert fk == {"orders": [("region", "products", "region"), ("sku", "products", "sku")]}

    def test_two_keys_of_one_table_stay_apart(self):
        rows = [
            *_redshift_fk_rows(
                "orders", "orders_customer_id_fkey", {2: "customer_id"}, [2], "customers", {1: "id"}, [1]
            ),
            *_redshift_fk_rows("orders", "orders_product_id_fkey", {3: "product_id"}, [3], "products", {1: "id"}, [1]),
        ]
        conn = _read_only_postgres(pk_rows=[], fk_rows=rows)
        fk, _ = RedshiftDialect().fetch_foreign_keys(conn, "public", ["orders"])
        assert fk == {"orders": [("customer_id", "customers", "id"), ("product_id", "products", "id")]}

    def test_the_arrays_are_read_as_text_too(self):
        rows = _redshift_fk_rows(
            "child", "child_a_fkey", {2: "a", 3: "b"}, "{2,3}", "parent", {1: "a", 2: "b"}, "{1,2}"
        )
        conn = _read_only_postgres(pk_rows=[("parent", "b", 2, "{1,2}"), ("parent", "a", 1, "{1,2}")], fk_rows=rows)
        pk, fk = RedshiftDialect().fetch_constraints(conn, "public", ["child", "parent"])
        assert pk == {"parent": ["a", "b"]}
        assert fk == {"child": [("a", "parent", "a"), ("b", "parent", "b")]}

    def test_the_statements_select_the_arrays_and_use_no_array_function(self):
        conn = _read_only_postgres(pk_rows=[], fk_rows=[])
        RedshiftDialect().fetch_constraints(conn, "public", ["orders"])
        pk_sql, fk_sql = (sql.lower() for sql, _ in conn.cursor_obj.calls)
        assert "con.conkey" in pk_sql and "con.conkey" in fk_sql and "con.confkey" in fk_sql
        for sql in (pk_sql, fk_sql):
            assert "unnest" not in sql and "generate_series" not in sql and "conparentid" not in sql
            assert "::regclass" not in sql


def _sql_server(pk_rows, fk_rows, *, fail=None):
    """A SQL Server stand-in: the ``sys`` catalog views answer; ``fail`` names a view whose statement raises."""

    def responder(sql, p):
        if fail and fail in sql:
            raise RuntimeError(f"Invalid column name in {fail}")
        if "sys.key_constraints" in sql:
            return pk_rows
        if "sys.foreign_keys" in sql:
            return fk_rows
        return []

    return _Conn(responder)


@pytest.mark.unit
class TestSqlServerConstraints:
    """Keys come from the sys catalog views; INFORMATION_SCHEMA cannot pair a composite key on SQL Server."""

    def test_declared_keys_are_read(self):
        conn = _sql_server(
            pk_rows=[("customers", "id"), ("orders", "id")],
            fk_rows=[("orders", "customer_id", "sales", "customers", "id")],
        )
        pk, fk, dropped = SqlServerDialect().fetch_constraint_details(conn, "sales", ["customers", "orders"])
        assert pk == {"customers": ["id"], "orders": ["id"]}
        assert fk == {"orders": [("customer_id", "customers", "id")]}
        assert dropped == {}
        statements = [sql.lower() for sql, _ in conn.cursor_obj.calls]
        assert len(statements) == 2
        # The column SQL Server's KEY_COLUMN_USAGE does not have, and the views that need it.
        assert all("position_in_unique_constraint" not in sql and "information_schema" not in sql for sql in statements)
        assert all(params == ("sales", "customers", "orders") for _, params in conn.cursor_obj.calls)

    def test_a_composite_key_keeps_the_order_of_the_key_and_pairs_by_position(self):
        conn = _sql_server(
            pk_rows=[("products", "region"), ("products", "sku")],
            fk_rows=[
                ("orders", "region", "sales", "products", "region"),
                ("orders", "sku", "sales", "products", "sku"),
            ],
        )
        pk, fk = SqlServerDialect().fetch_constraints(conn, "sales", ["orders", "products"])
        assert pk == {"products": ["region", "sku"]}
        assert fk == {"orders": [("region", "products", "region"), ("sku", "products", "sku")]}
        pk_sql, fk_sql = (" ".join(sql.lower().split()) for sql, _ in conn.cursor_obj.calls)
        assert "order by t.name, ic.key_ordinal" in pk_sql
        assert "sys.foreign_key_columns" in fk_sql and "order by t.name, fk.name, fkc.constraint_column_id" in fk_sql

    def test_target_in_another_schema_is_schema_qualified(self):
        conn = _sql_server(pk_rows=[], fk_rows=[("orders", "ship_region", "refdata", "regions", "code")])
        _, fk, dropped = SqlServerDialect().fetch_constraint_details(conn, "sales", ["orders"])
        assert fk == {"orders": [("ship_region", "refdata.regions", "code")]}
        assert dropped == {}

    def test_target_the_login_cannot_see_is_dropped_and_recorded_on_the_column(self, caplog):
        # No permission on the referenced table: its name and column come back NULL.
        conn = _sql_server(
            pk_rows=[],
            fk_rows=[
                ("orders", "customer_id", "sales", "customers", "id"),
                ("orders", "ship_region", None, None, None),
            ],
        )
        with caplog.at_level(logging.WARNING):
            _, fk, dropped = SqlServerDialect().fetch_constraint_details(conn, "sales", ["customers", "orders"])
        assert fk == {"orders": [("customer_id", "customers", "id")]}
        assert dropped == {"orders": {"ship_region": "a table the data source's login cannot see"}}
        assert any(r.message == "fk_dropped_target_not_visible_to_login" for r in caplog.records)

    def test_empty_tables_no_query(self):
        conn = _Conn(lambda sql, p: [])
        assert SqlServerDialect().fetch_constraint_details(conn, "sales", []) == ({}, {}, {})
        assert conn.cursor_obj.calls == []

    def test_a_failing_statement_is_raised_not_read_as_no_keys(self):
        conn = _sql_server(pk_rows=[("orders", "id")], fk_rows=[], fail="sys.foreign_keys")
        assert SqlServerDialect().fetch_primary_keys(conn, "sales", ["orders"]) == {"orders": ["id"]}
        with pytest.raises(RuntimeError):
            SqlServerDialect().fetch_foreign_keys(conn, "sales", ["orders"])


@pytest.mark.unit
class TestMySqlDialect:
    def test_fk_uses_key_column_usage_not_constraint_column_usage(self):
        captured = []

        def responder(sql, p):
            captured.append(sql)
            if "referenced_table_name is not null" in sql:
                return [("orders", "customer_id", "shop", "customers", "id")]
            if "constraint_name = 'primary'" in sql:
                return [("orders", "id")]
            return []

        pk, fk = MySqlDialect().fetch_constraints(_Conn(responder), "shop", ["orders"])
        assert pk == {"orders": ["id"]}
        assert fk == {"orders": [("customer_id", "customers", "id")]}
        # MySQL has no constraint_column_usage view — must not be referenced.
        assert not any("constraint_column_usage" in s for s in captured)

    def test_a_key_into_another_database_names_that_database(self):
        """A MySQL schema is a database. The bare name would be taken for a table of the scanned one."""
        rows = [
            ("orders", "customer_id", "shop", "customers", "id"),
            ("orders", "region", "refdata", "regions", "code"),
            ("orders", "legacy_customer_id", "archive", "Customers", "id"),
        ]
        conn = _Conn(lambda sql, p: rows if "referenced_table_name is not null" in sql else [])
        _, fk, dropped = MySqlDialect().fetch_constraint_details(conn, "shop", ["customers", "orders"])
        assert fk == {"orders": [("customer_id", "customers", "id"), ("region", "refdata.regions", "code")]}
        # A table of the scanned database has the target's name: not recorded as a key to it.
        assert dropped == {"orders": {"legacy_customer_id": "archive.Customers"}}
        assert "referenced_table_schema" in conn.cursor_obj.calls[-1][0].lower()

    def test_the_word_mysql_puts_in_a_view_s_comment_is_not_a_description(self):
        """``information_schema.tables.table_comment`` is the literal ``VIEW`` for a view."""

        def responder(sql, p):
            if "from information_schema.tables" in sql:
                assert "table_type <> 'view'" in sql
                return [("customers", "客户")]
            return []

        tables, columns = MySqlDialect().fetch_descriptions(_Conn(responder), "shop", ["big_orders", "customers"])
        assert tables == {"customers": "客户"}
        assert columns == {}


@pytest.mark.unit
class TestSnowflakeDialect:
    # Column headers as Snowflake actually returns them for these SHOW commands
    # (confirmed against a live account, TPCDS_SF10TCL).
    _PK_COLS = [
        "created_on",
        "database_name",
        "schema_name",
        "table_name",
        "column_name",
        "key_sequence",
        "constraint_name",
        "rely",
        "comment",
    ]
    _FK_COLS = [
        "created_on",
        "pk_database_name",
        "pk_schema_name",
        "pk_table_name",
        "pk_column_name",
        "fk_database_name",
        "fk_schema_name",
        "fk_table_name",
        "fk_column_name",
        "key_sequence",
        "update_rule",
        "delete_rule",
        "fk_name",
        "pk_name",
        "deferrability",
        "rely",
        "comment",
    ]

    def _describer(self, sql):
        if "show primary keys" in sql:
            return self._PK_COLS
        if "show imported keys" in sql:
            return self._FK_COLS
        return None

    def test_fetch_constraints_uses_show_commands_not_key_column_usage(self):
        # Snowflake's INFORMATION_SCHEMA has no KEY_COLUMN_USAGE, so the inherited
        # ANSI query raises and constraint discovery silently yields empty.
        # Constraints must come from SHOW PRIMARY KEYS / SHOW IMPORTED KEYS, read
        # by column name. Uses a composite PK (CATALOG_RETURNS has a 2-column PK).
        def responder(sql, p):
            if "show primary keys" in sql:
                return [
                    ("2025", "DB", "TPCDS", "CATALOG_RETURNS", "CR_ITEM_SK", 1, "c", "true", ""),
                    ("2025", "DB", "TPCDS", "CATALOG_RETURNS", "CR_ORDER_NUMBER", 2, "c", "true", ""),
                ]
            if "show imported keys" in sql:
                return [
                    (
                        "2025",
                        "DB",
                        "TPCDS",
                        "CALL_CENTER",
                        "CC_CALL_CENTER_SK",
                        "DB",
                        "TPCDS",
                        "CATALOG_RETURNS",
                        "CR_CALL_CENTER_SK",
                        1,
                        "NO ACTION",
                        "NO ACTION",
                        "fk",
                        "pk",
                        "NOT DEFERRABLE",
                        "true",
                        "",
                    ),
                ]
            return []

        conn = _Conn(responder, self._describer)
        pk, fk = SnowflakeDialect().fetch_constraints(conn, "TPCDS", ["CATALOG_RETURNS"])

        assert pk == {"CATALOG_RETURNS": ["CR_ITEM_SK", "CR_ORDER_NUMBER"]}
        assert fk == {"CATALOG_RETURNS": [("CR_CALL_CENTER_SK", "CALL_CENTER", "CC_CALL_CENTER_SK")]}
        # Must use SHOW commands, never the non-existent ANSI view.
        assert any("show primary keys" in s.lower() for s, _ in conn.cursor_obj.calls)
        assert any("show imported keys" in s.lower() for s, _ in conn.cursor_obj.calls)
        assert all("key_column_usage" not in s.lower() for s, _ in conn.cursor_obj.calls)

    def test_fetch_constraints_filters_to_requested_tables(self):
        # SHOW ... IN SCHEMA returns every key in the schema; only the requested
        # tables' constraints are kept.
        def responder(sql, p):
            if "show primary keys" in sql:
                return [
                    ("2025", "DB", "TPCDS", "CATALOG_RETURNS", "CR_ITEM_SK", 1, "c", "true", ""),
                    ("2025", "DB", "TPCDS", "STORE_SALES", "SS_ITEM_SK", 1, "c", "true", ""),
                ]
            return []

        conn = _Conn(responder, self._describer)
        pk, fk = SnowflakeDialect().fetch_constraints(conn, "TPCDS", ["CATALOG_RETURNS"])

        assert pk == {"CATALOG_RETURNS": ["CR_ITEM_SK"]}
        assert "STORE_SALES" not in pk

    def test_fetch_constraints_preserves_caller_casing_and_quotes_identifiers(self):
        # SHOW output is uppercase, but the returned dict must be keyed by the
        # caller's ORIGINAL casing (jdbc._discover_schema reads it back by the
        # names it passed) — so a lowercase request yields lowercase keys. And the
        # schema/database identifiers must be double-quoted (doubling to escape),
        # so a name with special characters builds valid SQL rather than a
        # malformed SHOW ... IN SCHEMA.
        class _DbConn(_Conn):
            database = 'my"db'  # embedded quote must be doubled when quoting

        def responder(sql, p):
            if "show primary keys" in sql:
                return [
                    ("2025", "DB", "odd schema", "CATALOG_RETURNS", "CR_ITEM_SK", 1, "c", "true", ""),
                ]
            return []

        conn = _DbConn(responder, self._describer)
        pk, fk = SnowflakeDialect().fetch_constraints(conn, "odd schema", ["catalog_returns"])

        # Returned key matches the caller's lowercase input, not SHOW's uppercase.
        assert pk == {"catalog_returns": ["CR_ITEM_SK"]}
        # Schema and database are quoted, with the embedded quote doubled.
        show_sql = next(s for s, _ in conn.cursor_obj.calls if "show primary keys" in s.lower())
        assert '"my""db"."odd schema"' in show_sql

    def test_fetch_constraints_empty_tables_no_query(self):
        conn = _Conn(lambda sql, p: [], self._describer)
        assert SnowflakeDialect().fetch_constraints(conn, "TPCDS", []) == ({}, {})
        assert conn.cursor_obj.calls == []

    def test_fetch_constraints_pk_failure_is_isolated_from_fk(self):
        # Per-side best-effort: if PK discovery fails, FK discovery still runs
        # (and vice versa), mirroring the swallow-and-continue contract.
        def responder(sql, p):
            if "show primary keys" in sql:
                raise RuntimeError("boom")
            if "show imported keys" in sql:
                return [
                    (
                        "2025",
                        "DB",
                        "TPCDS",
                        "CALL_CENTER",
                        "CC_CALL_CENTER_SK",
                        "DB",
                        "TPCDS",
                        "CATALOG_RETURNS",
                        "CR_CALL_CENTER_SK",
                        1,
                        "NO ACTION",
                        "NO ACTION",
                        "fk",
                        "pk",
                        "NOT DEFERRABLE",
                        "true",
                        "",
                    ),
                ]
            return []

        conn = _Conn(responder, self._describer)
        pk, fk = SnowflakeDialect().fetch_constraints(conn, "TPCDS", ["CATALOG_RETURNS"])

        assert pk == {}
        assert fk == {"CATALOG_RETURNS": [("CR_CALL_CENTER_SK", "CALL_CENTER", "CC_CALL_CENTER_SK")]}

    @staticmethod
    def _imported_key(pk_database, pk_schema, pk_table, pk_column, fk_table, fk_column, *, key_sequence=1):
        """One SHOW IMPORTED KEYS row for a key declared on DB.SALES.<fk_table>."""
        return (
            "2025", pk_database, pk_schema, pk_table, pk_column, "DB", "SALES", fk_table, fk_column, key_sequence,
            "NO ACTION", "NO ACTION", "fk", "pk", "NOT DEFERRABLE", "true", "",
        )  # fmt: skip

    def _fk_for(self, rows, tables):
        def responder(sql, p):
            if "show imported keys" in sql:
                return rows
            return []

        _, fk = SnowflakeDialect().fetch_constraints(_Conn(responder, self._describer), "SALES", tables)
        return fk

    def test_fetch_constraints_same_schema_fk_keeps_bare_target(self):
        rows = [self._imported_key("DB", "SALES", "CUSTOMERS", "ID", "ORDERS", "CUSTOMER_ID")]

        fk = self._fk_for(rows, ["ORDERS", "CUSTOMERS"])

        assert fk == {"ORDERS": [("CUSTOMER_ID", "CUSTOMERS", "ID")]}

    def test_fetch_constraints_cross_schema_fk_shadowed_by_local_table_is_dropped(self, caplog):
        # SALES.ORDERS.CUSTOMER_ID -> CRM.CUSTOMERS.ID while SALES has its own
        # CUSTOMERS: recording the bare name would point the key at SALES.CUSTOMERS.
        rows = [self._imported_key("DB", "CRM", "CUSTOMERS", "ID", "ORDERS", "CUSTOMER_ID")]

        with caplog.at_level(logging.WARNING):
            fk = self._fk_for(rows, ["ORDERS", "CUSTOMERS"])

        assert fk == {}
        dropped = [r for r in caplog.records if r.getMessage() == "snowflake_fk_dropped"]
        assert len(dropped) == 1
        assert dropped[0].reason == "target_name_shadowed_by_scanned_schema"
        assert (dropped[0].target_schema, dropped[0].target_table) == ("CRM", "CUSTOMERS")

    def test_fetch_constraints_cross_schema_fk_shadowed_case_insensitively_is_dropped(self):
        # A quoted local "customers" still shadows CRM.CUSTOMERS for consumers
        # that compare table names without case.
        rows = [self._imported_key("DB", "CRM", "CUSTOMERS", "ID", "ORDERS", "CUSTOMER_ID")]

        assert self._fk_for(rows, ["ORDERS", "customers"]) == {}

    def test_fetch_constraints_cross_schema_fk_without_local_twin_is_schema_qualified(self):
        rows = [self._imported_key("DB", "CRM", "CUSTOMERS", "ID", "ORDERS", "CUSTOMER_ID")]

        fk = self._fk_for(rows, ["ORDERS"])

        assert fk == {"ORDERS": [("CUSTOMER_ID", "CRM.CUSTOMERS", "ID")]}

    def test_fetch_constraints_composite_cross_schema_fk_qualifies_every_column(self):
        rows = [
            self._imported_key("DB", "CRM", "ACCOUNTS", "REGION", "ORDERS", "ACCT_REGION", key_sequence=1),
            self._imported_key("DB", "CRM", "ACCOUNTS", "ACCT_NO", "ORDERS", "ACCT_NO", key_sequence=2),
        ]

        fk = self._fk_for(rows, ["ORDERS"])

        assert fk == {"ORDERS": [("ACCT_REGION", "CRM.ACCOUNTS", "REGION"), ("ACCT_NO", "CRM.ACCOUNTS", "ACCT_NO")]}

    def test_fetch_constraints_cross_database_fk_is_dropped(self, caplog):
        # Same schema NAME in another database is still another table; a source
        # covers one database, so the key cannot be represented.
        rows = [self._imported_key("OTHER_DB", "SALES", "CUSTOMERS", "ID", "ORDERS", "CUSTOMER_ID")]

        with caplog.at_level(logging.WARNING):
            fk = self._fk_for(rows, ["ORDERS"])

        assert fk == {}
        dropped = [r for r in caplog.records if r.getMessage() == "snowflake_fk_dropped"]
        assert [r.reason for r in dropped] == ["target_in_other_database"]
        assert dropped[0].target_database == "OTHER_DB"

    def test_fetch_constraints_drop_keeps_other_keys_of_the_same_table(self):
        rows = [
            self._imported_key("DB", "CRM", "CUSTOMERS", "ID", "ORDERS", "CUSTOMER_ID"),
            self._imported_key("DB", "SALES", "STORES", "ID", "ORDERS", "STORE_ID"),
        ]

        fk = self._fk_for(rows, ["ORDERS", "CUSTOMERS", "STORES"])

        assert fk == {"ORDERS": [("STORE_ID", "STORES", "ID")]}

    def test_fetch_constraints_quoted_case_twins_keep_their_own_keys(self):
        # "orders" (quoted) and ORDERS are two tables; SHOW reports each as stored.
        def responder(sql, p):
            if "show primary keys" in sql:
                return [
                    ("2025", "DB", "SALES", "orders", "ORDER_ID", 1, "c", "true", ""),
                    ("2025", "DB", "SALES", "ORDERS", "ID", 1, "c", "true", ""),
                ]
            if "show imported keys" in sql:
                return [self._imported_key("DB", "SALES", "CUSTOMERS", "ID", "orders", "CUSTOMER_ID")]
            return []

        pk, fk = SnowflakeDialect().fetch_constraints(
            _Conn(responder, self._describer), "SALES", ["orders", "ORDERS", "CUSTOMERS"]
        )

        assert pk == {"orders": ["ORDER_ID"], "ORDERS": ["ID"]}
        assert fk == {"orders": [("CUSTOMER_ID", "CUSTOMERS", "ID")]}

    def test_fetch_constraints_case_insensitive_match_ambiguous_resolves_nothing(self):
        # The caller asked for two spellings that both fold to ORDERS; a SHOW row
        # for a third spelling must not be attributed to either of them.
        def responder(sql, p):
            if "show primary keys" in sql:
                return [("2025", "DB", "SALES", "Orders", "ID", 1, "c", "true", "")]
            return []

        pk, _ = SnowflakeDialect().fetch_constraints(_Conn(responder, self._describer), "SALES", ["orders", "ORDERS"])

        assert pk == {}

    def _details_for(self, rows, tables):
        def responder(sql, p):
            if "show imported keys" in sql:
                return rows
            return []

        return SnowflakeDialect().fetch_constraint_details(_Conn(responder, self._describer), "SALES", tables)

    def test_fetch_constraint_details_shadowed_cross_schema_fk_reports_declared_target(self):
        rows = [
            self._imported_key("DB", "CRM", "CUSTOMERS", "ID", "ORDERS", "CUSTOMER_ID"),
            self._imported_key("DB", "SALES", "STORES", "ID", "ORDERS", "STORE_ID"),
        ]

        _, fk, dropped = self._details_for(rows, ["ORDERS", "CUSTOMERS", "STORES"])

        assert fk == {"ORDERS": [("STORE_ID", "STORES", "ID")]}
        assert dropped == {"ORDERS": {"CUSTOMER_ID": "DB.CRM.CUSTOMERS"}}

    def test_fetch_constraint_details_cross_database_fk_reports_declared_target(self):
        rows = [self._imported_key("OTHER_DB", "SALES", "CUSTOMERS", "ID", "ORDERS", "CUSTOMER_ID")]

        _, fk, dropped = self._details_for(rows, ["ORDERS"])

        assert fk == {}
        assert dropped == {"ORDERS": {"CUSTOMER_ID": "OTHER_DB.SALES.CUSTOMERS"}}

    def test_fetch_constraint_details_kept_keys_report_nothing_dropped(self):
        rows = [
            self._imported_key("DB", "SALES", "CUSTOMERS", "ID", "ORDERS", "CUSTOMER_ID"),
            self._imported_key("DB", "CRM", "ACCOUNTS", "ID", "ORDERS", "ACCOUNT_ID"),
        ]

        _, fk, dropped = self._details_for(rows, ["ORDERS", "CUSTOMERS"])

        assert fk == {"ORDERS": [("CUSTOMER_ID", "CUSTOMERS", "ID"), ("ACCOUNT_ID", "CRM.ACCOUNTS", "ID")]}
        assert dropped == {}

    def test_discover_schema_dropped_fk_marks_column_unrepresentable(self):
        # Discovery output must carry the dropped key's real target on its column,
        # so relationship inference later knows not to guess one.
        from coa_sources.database.connectors.jdbc import JdbcConnector  # noqa: PLC0415

        class _Dialect(SnowflakeDialect):
            def list_tables(self, conn, schema):
                return ["ORDERS", "CUSTOMERS"]

            def fetch_columns(self, conn, schema, tables):
                return [
                    ("ORDERS", "ID", "NUMBER", False),
                    ("ORDERS", "CUSTOMER_ID", "NUMBER", True),
                    ("CUSTOMERS", "ID", "NUMBER", False),
                ]

        rows = [self._imported_key("DB", "CRM", "CUSTOMERS", "ID", "ORDERS", "CUSTOMER_ID")]

        def responder(sql, p):
            return rows if "show imported keys" in sql else []

        tables = JdbcConnector._discover_schema(
            _Conn(responder, self._describer),
            _Dialect(),
            schema_name="SALES",
            table_include=None,
            table_exclude=None,
            data_source_id="ds",
            namespace_id="ns",
        )

        orders = next(t for t in tables if t.name == "ORDERS")
        assert orders.foreign_keys == []
        markers = {c.name: c.unrepresentable_fk_target for c in orders.columns}
        assert markers == {"ID": "", "CUSTOMER_ID": "DB.CRM.CUSTOMERS"}


@pytest.mark.unit
class TestOracleDialect:
    def test_list_schemas_uses_all_users(self):
        conn = _Conn(lambda sql, p: [("HR",), ("SALES",)] if "all_users" in sql else [])
        assert OracleDialect().list_schemas(conn) == ["HR", "SALES"]

    def test_list_tables_binds_owner_once_per_value_not_per_occurrence(self):
        """A reused bind must not require a second value.

        The UNION references the owner twice. With positional `:1` binds
        python-oracledb counts each OCCURRENCE, so one value for two `:1`s
        failed every Oracle discovery with:
            DPY-4009: 2 positional bind values are required but 1 were provided
        A named bind is supplied once and may be referenced freely.
        """
        conn = _Conn(lambda sql, p: [("EMP",), ("DEPT",)] if "all_tables" in sql else [])
        assert OracleDialect().list_tables(conn, "HR") == ["EMP", "DEPT"]
        sql, params = conn.cursor_obj.calls[0]
        # Named bind, referenced twice, supplied once.
        assert sql.count(":owner") == 2
        assert ":1" not in sql
        assert params == {"owner": "HR"}

    def test_fetch_columns_uses_all_tab_columns_with_named_binds(self):
        rows = [("EMP", "ID", "NUMBER", "N"), ("EMP", "NAME", "VARCHAR2", "Y")]
        conn = _Conn(lambda sql, p: rows if "all_tab_columns" in sql else [])
        out = OracleDialect().fetch_columns(conn, "HR", ["EMP", "DEPT"])
        assert out == [("EMP", "ID", "NUMBER", False), ("EMP", "NAME", "VARCHAR2", True)]
        sql, params = conn.cursor_obj.calls[0]
        assert ":1" in sql and ":2" in sql and ":3" in sql  # owner + 2 table binds
        assert params == ("HR", "EMP", "DEPT")

    def test_fetch_constraints_uses_all_constraints(self):
        def responder(sql, p):
            if "constraint_type = 'p'" in sql:
                return [("EMP", "ID")]
            if "constraint_type = 'r'" in sql:
                return [("EMP", "DEPT_ID", "DEPT", "ID")]
            return []

        pk, fk = OracleDialect().fetch_constraints(_Conn(responder), "HR", ["EMP"])
        assert pk == {"EMP": ["ID"]}
        assert fk == {"EMP": [("DEPT_ID", "DEPT", "ID")]}


@pytest.mark.unit
class TestConnectLazyImports:
    """connect() must lazily import the right driver and pass sane args."""

    def _run_connect(self, dialect, module_name):
        mod = MagicMock()
        with patch.dict(sys.modules, {module_name: mod}):
            dialect.connect(host="h.example.com", port=1, database="db", user="u", password="p", options={})
        return mod

    def test_postgres_uses_pg8000_with_tls(self):
        mod = self._run_connect(PostgresDialect(), "pg8000")
        assert mod.connect.call_args.kwargs["ssl_context"] is True
        assert mod.connect.call_args.kwargs["database"] == "db"

    def test_mysql_uses_pymysql_with_ssl_context(self):
        mod = self._run_connect(MySqlDialect(), "pymysql")
        assert "ssl" in mod.connect.call_args.kwargs

    def test_sqlserver_uses_pytds_server_kwarg(self):
        mod = self._run_connect(SqlServerDialect(), "pytds")
        assert mod.connect.call_args.kwargs["server"] == "h.example.com"

    def test_oracle_uses_oracledb_dsn(self):
        mod = self._run_connect(OracleDialect(), "oracledb")
        assert mod.connect.call_args.kwargs["dsn"] == "h.example.com:1/db"

    def test_snowflake_derives_account_and_passes_warehouse(self):
        snow = MagicMock()
        mod = snow.connector  # `snowflake.connector` attribute resolves to this
        with patch.dict(sys.modules, {"snowflake": snow, "snowflake.connector": mod}):
            SnowflakeDialect().connect(
                host="acme.snowflakecomputing.com",
                port=443,
                database="db",
                user="u",
                password="p",
                options={"warehouse": "WH", "role": "R"},
            )
        assert mod.connect.call_args.kwargs["account"] == "acme"
        assert mod.connect.call_args.kwargs["warehouse"] == "WH"
        assert mod.connect.call_args.kwargs["role"] == "R"

    def test_snowflake_invalid_host_raises(self):
        with pytest.raises(ValueError, match="Invalid Snowflake host"):
            SnowflakeDialect().connect(host="bad-host", port=443, database="db", user="u", password="p")


@pytest.mark.unit
def test_information_schema_dialect_is_base_for_relational_engines():
    for cls in (PostgresDialect, MySqlDialect, SqlServerDialect, SnowflakeDialect):
        assert issubclass(cls, InformationSchemaDialect)
    # Oracle is NOT information_schema-based.
    assert not issubclass(OracleDialect, InformationSchemaDialect)


@pytest.mark.unit
class TestFetchDistinctValues:
    """InformationSchemaDialect.fetch_distinct_values — categorical-value sampling.

    Two queries per column: a ``COUNT(*), COUNT(DISTINCT col)`` aggregate gates
    on cardinality + repetition, then ``SELECT DISTINCT`` pulls the values.
    """

    def _dialect(self):
        return PostgresDialect()

    @staticmethod
    def _responder(*, total, distinct, values):
        """Build a responder answering both the count aggregate and DISTINCT."""

        def responder(sql, params):
            if "count(" in sql:
                return [(total, distinct)]
            if "select distinct" in sql:
                return list(values)
            return []

        return responder

    def test_low_cardinality_repeated_column_returns_values(self):
        # 2 distinct values over 37 rows → enum-like → keep
        conn = _Conn(self._responder(total=37, distinct=2, values=[("RETURNED",), ("RETURN_REQUESTED",)]))
        out = self._dialect().fetch_distinct_values(conn, "coa_demo", "orders", ["return_state"], max_distinct=50)
        assert out == {"return_state": ["RETURNED", "RETURN_REQUESTED"]}

    def test_high_cardinality_column_skipped(self):
        # 5000 distinct > max_distinct(50) → skip before running DISTINCT
        conn = _Conn(self._responder(total=9000, distinct=5000, values=[]))
        out = self._dialect().fetch_distinct_values(conn, "s", "t", ["id"], max_distinct=50)
        assert "id" not in out

    def test_unique_identifier_in_small_table_skipped(self):
        # distinct == total (a unique id) — even at 37 rows (< max_distinct)
        # the repetition test rejects it, where a count-only cap would not.
        conn = _Conn(self._responder(total=37, distinct=37, values=[(f"C-{i}",) for i in range(37)]))
        out = self._dialect().fetch_distinct_values(conn, "s", "return_requests", ["customer_id"], max_distinct=50)
        assert "customer_id" not in out

    def test_empty_column_skipped(self):
        # all-null/empty column → 0 distinct → skip
        conn = _Conn(self._responder(total=0, distinct=0, values=[]))
        out = self._dialect().fetch_distinct_values(conn, "s", "t", ["c"], max_distinct=50)
        assert "c" not in out

    def test_low_repetition_freetext_skipped(self):
        # A near-unique free-text/name column (e.g. first names where each value
        # appears only ~twice: 30 distinct in 60 rows, ratio 2.0) is NOT a useful
        # enum. Passes the distinct<=50 cap but fails MIN_REPETITION_FACTOR=3
        # (60 < 3*30=90) → skipped.
        conn = _Conn(self._responder(total=60, distinct=30, values=[(f"name{i}",) for i in range(30)]))
        out = self._dialect().fetch_distinct_values(conn, "s", "customers", ["first_name"], max_distinct=50)
        assert "first_name" not in out

    def test_sampling_error_is_swallowed_per_column(self):
        def responder(sql, params):
            raise RuntimeError("permission denied")

        conn = _Conn(responder)
        # must not raise; returns empty for the failing column
        out = self._dialect().fetch_distinct_values(conn, "s", "t", ["c"], max_distinct=50)
        assert out == {}

    def test_long_freetext_values_dropped_by_shape_filter(self):
        # A column whose values are long free text (500 chars) is not an enum —
        # the value-shape backstop drops it even though counts would pass.
        conn = _Conn(self._responder(total=10, distinct=1, values=[("x" * 500,)]))
        out = self._dialect().fetch_distinct_values(conn, "s", "t", ["c"], max_distinct=50)
        assert "c" not in out

    def test_values_are_length_capped(self):
        # A per-value 100-char storage cap still applies to values that survive
        # the shape filter. Use many short values + one oversized one so the SET
        # average stays under the ≤40-char shape threshold (column kept), then
        # assert the oversized value was truncated to 100 chars.
        vals = [(f"S{i}",) for i in range(9)] + [("Z" * 250,)]
        conn = _Conn(self._responder(total=100, distinct=10, values=vals))
        out = self._dialect().fetch_distinct_values(conn, "s", "t", ["code"], max_distinct=50)
        assert "code" in out
        assert max(len(v) for v in out["code"]) == 100

    def test_postgres_quotes_identifiers_with_double_quotes(self):
        conn = _Conn(self._responder(total=10, distinct=2, values=[("A",), ("B",)]))
        PostgresDialect().fetch_distinct_values(conn, "s", "t", ["c"], max_distinct=50)
        sqls = [sql for sql, _ in conn.cursor_obj.calls]
        assert any('"c"' in sql and "LIMIT 50" in sql and "select distinct" in sql.lower() for sql in sqls)

    def test_mysql_quotes_identifiers_with_backticks(self):
        # MySQL reads "x" as a string literal under default sql_mode, so a
        # backtick-quoted identifier is required for sampling to work at all.
        conn = _Conn(self._responder(total=10, distinct=2, values=[("A",), ("B",)]))
        MySqlDialect().fetch_distinct_values(conn, "s", "t", ["c"], max_distinct=50)
        sqls = [sql for sql, _ in conn.cursor_obj.calls]
        assert all('"' not in sql for sql in sqls)
        assert any("`c`" in sql for sql in sqls)

    def test_sqlserver_uses_top_not_limit(self):
        # SQL Server has no LIMIT clause — it must use SELECT DISTINCT TOP N.
        conn = _Conn(self._responder(total=10, distinct=2, values=[("A",), ("B",)]))
        SqlServerDialect().fetch_distinct_values(conn, "s", "t", ["c"], max_distinct=50)
        distinct_sqls = [sql for sql, _ in conn.cursor_obj.calls if "select distinct" in sql.lower()]
        assert distinct_sqls
        assert all("LIMIT" not in sql and "TOP 50" in sql for sql in distinct_sqls)


@pytest.mark.unit
class TestEnumValueShapeFilter:
    """Enum detection is DATA-driven, never name-driven. The value-shape filter
    separates low-cardinality free-text from genuine categories by the shape of
    the sampled values — so a `category_name`/`payment_type` enum is kept while a
    short free-text column is dropped, both decided by their values not names."""

    def test_value_shape_rejects_freetext_keeps_codes(self):
        from coa_sources.database.connectors.dialects import values_look_categorical

        assert values_look_categorical(["RETURNED", "RETURN_REQUESTED"]) is True
        assert values_look_categorical(["amazon.de", "amazon.com"]) is True
        assert values_look_categorical(["StandardReturnSOP", "FraudReviewSOP"]) is True
        # free text: long / sentence-like
        assert values_look_categorical(["The box arrived but was empty. Please refund."]) is False
        assert (
            values_look_categorical(["Warranty active, defect confirmed", "Fraud review: multiple prior claims"])
            is False
        )
        assert values_look_categorical([]) is False

    def test_name_containing_columns_are_NOT_dropped_by_name(self):
        # A real enum whose NAME contains "name"/"type" (category_name,
        # payment_type) must be sampled — the guard is purely cardinality +
        # value shape, so short repeated codes are kept regardless of the name.
        def responder(sql, params):
            if "count(" in sql:
                return [(200, 4)]  # 4 distinct over 200 rows → enum-like
            if "select distinct" in sql:
                return [("Electronics",), ("Books",), ("Home",), ("Toys",)]
            return []

        conn = _Conn(responder)
        out = PostgresDialect().fetch_distinct_values(conn, "s", "products", ["category_name"], max_distinct=25)
        assert out == {"category_name": ["Electronics", "Books", "Home", "Toys"]}

    def test_low_cardinality_freetext_dropped_by_value_shape(self):
        # A column that passes the cardinality gate but holds sentence-like
        # values (e.g. a low-distinct "comment") is dropped by value shape.
        def responder(sql, params):
            if "count(" in sql:
                return [(100, 2)]
            if "select distinct" in sql:
                return [
                    ("The box arrived but was empty. Please refund.",),
                    ("Item was missing when I opened the package.",),
                ]
            return []

        conn = _Conn(responder)
        out = PostgresDialect().fetch_distinct_values(conn, "s", "t", ["note"], max_distinct=25)
        assert out == {}


@pytest.mark.unit
class TestRunRollsBackOnError:
    """_run() must roll back on a failed statement so a poisoned Postgres/Redshift
    transaction cannot make the next query fail with a misleading 25P02."""

    class _AbortableCursor:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, params=()):
            # Model Postgres/Redshift: once the txn is aborted, every statement is
            # rejected with 25P02 until an explicit rollback.
            if self._conn.aborted:
                raise RuntimeError(
                    "25P02: current transaction is aborted, commands ignored until end of transaction block"
                )
            if "will_fail" in sql.lower():
                self._conn.aborted = True
                raise RuntimeError("42883: catalog query failed")
            self._rows = [(1,)]

        def fetchall(self):
            return self._rows

        def close(self):
            pass

    class _AbortableConn:
        """pg8000-style: autocommit off; an errored statement poisons the session
        until rollback() is called."""

        def __init__(self, rollback_raises=False):
            self.aborted = False
            self.rollbacks = 0
            self._rollback_raises = rollback_raises

        def cursor(self):
            return TestRunRollsBackOnError._AbortableCursor(self)

        def rollback(self):
            self.rollbacks += 1
            if self._rollback_raises:
                raise RuntimeError("connection reset during rollback")
            self.aborted = False

    def test_next_query_succeeds_after_a_swallowed_failure(self):
        from coa_sources.database.connectors.dialects import _run

        conn = self._AbortableConn()
        assert _run(conn, "SELECT nspname FROM pg_catalog.pg_namespace") == [(1,)]

        # A best-effort catalog query errors and is swallowed by a _safe_* caller.
        with pytest.raises(RuntimeError, match="42883"):
            _run(conn, "SELECT will_fail", ("public",))

        # _run must have rolled back, so the NEXT query on the same connection works.
        assert conn.rollbacks == 1
        assert conn.aborted is False
        assert _run(conn, "SELECT relname FROM pg_catalog.pg_class WHERE relnamespace = %s", ("public",)) == [(1,)]

    def test_reraises_original_error_even_if_rollback_fails(self):
        from coa_sources.database.connectors.dialects import _run

        conn = self._AbortableConn(rollback_raises=True)
        # The original catalog error must surface, not the rollback failure.
        with pytest.raises(RuntimeError, match="42883"):
            _run(conn, "SELECT will_fail")
        assert conn.rollbacks == 1

    def test_no_rollback_on_success(self):
        from coa_sources.database.connectors.dialects import _run

        conn = self._AbortableConn()
        assert _run(conn, "SELECT 1") == [(1,)]
        assert conn.rollbacks == 0
