# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""What schema discovery reads as a login that holds only ``SELECT``.

A data source is given a read-only login. Each test declares tables, keys,
comments and a view as the engine's administrator, grants a second login
``SELECT`` and nothing else, and requires the dialect to read the same catalog
through that login as it reads through the administrator's.

The composite key is declared as ``(region, sku)`` on tables whose columns are
created in another order, so a statement that sorts by column position, or pairs
a foreign key's columns with the referenced columns as a product, fails here.
"""

from __future__ import annotations

import secrets
from typing import Any

import pytest
from coa_sources.database.connectors.dialects import (
    Dialect,
    MySqlDialect,
    PostgresDialect,
    RedshiftDialect,
    SqlServerDialect,
)

from .conftest import Engine, execute_all

pytestmark = pytest.mark.integ

TABLES = ["big_orders", "customers", "orders", "products"]
PRIMARY_KEYS = {"customers": ["id"], "orders": ["id"], "products": ["region", "sku"]}
FOREIGN_KEYS_IN_SCHEMA = [
    ("customer_id", "customers", "id"),
    ("region", "products", "region"),
    ("sku", "products", "sku"),
]
DESCRIPTIONS = ({"customers": "客户"}, {"customers": {"name": "客户名"}})


def _catalog(dialect: Dialect, conn: Any, schema: str) -> dict[str, Any]:
    """Everything discovery reads from the catalog for one schema."""
    tables = dialect.list_tables(conn, schema)
    pk, fk, dropped = dialect.fetch_constraint_details(conn, schema, tables)
    return {
        "schema_listed": schema in dialect.list_schemas(conn),
        "tables": tables,
        "views": dialect.list_views(conn, schema),
        "columns": dialect.fetch_columns(conn, schema, tables),
        "primary_keys": pk,
        "foreign_keys": {table: sorted(refs) for table, refs in fk.items()},
        "dropped_foreign_keys": dropped,
        "descriptions": dialect.fetch_descriptions(conn, schema, tables),
        "schema_description": dialect.fetch_database_description(conn, schema),
    }


def _assert_declared_catalog(catalog: dict[str, Any], *, foreign_keys: list[tuple[str, str, str]]) -> None:
    assert catalog["schema_listed"]
    assert catalog["tables"] == TABLES
    assert catalog["views"] == ["big_orders"]
    assert len(catalog["columns"]) == 15
    assert catalog["primary_keys"] == PRIMARY_KEYS
    assert catalog["foreign_keys"] == {"orders": sorted(foreign_keys)}
    assert catalog["dropped_foreign_keys"] == {}
    assert catalog["descriptions"] == DESCRIPTIONS


def test_postgres_read_only_login_reads_keys_comments_and_views(postgres: Engine) -> None:
    reader_password = secrets.token_hex(16)
    admin = postgres.admin("postgres")
    execute_all(
        admin,
        [
            "CREATE SCHEMA refdata",
            "CREATE TABLE refdata.regions (code text PRIMARY KEY)",
            "CREATE SCHEMA sales",
            "COMMENT ON SCHEMA sales IS '销售'",
            "CREATE TABLE sales.customers (id int PRIMARY KEY, name text)",
            "COMMENT ON TABLE sales.customers IS '客户'",
            "COMMENT ON COLUMN sales.customers.name IS '客户名'",
            "CREATE TABLE sales.products (sku text, region text, title text, PRIMARY KEY (region, sku))",
            "CREATE TABLE sales.orders ("
            " id int PRIMARY KEY,"
            " customer_id int REFERENCES sales.customers (id),"
            " region text, sku text,"
            " ship_region text REFERENCES refdata.regions (code),"
            " FOREIGN KEY (region, sku) REFERENCES sales.products (region, sku))",
            "CREATE VIEW sales.big_orders AS SELECT * FROM sales.orders WHERE id > 100",
            f"CREATE ROLE coa_reader LOGIN PASSWORD '{reader_password}'",
            "GRANT USAGE ON SCHEMA sales TO coa_reader",
            "GRANT SELECT ON ALL TABLES IN SCHEMA sales TO coa_reader",
        ],
    )
    reader = postgres.connect("coa_reader", reader_password, "postgres")
    try:
        dialect = PostgresDialect()
        as_reader = _catalog(dialect, reader, "sales")
        # The key into refdata is read although the login cannot use that schema.
        _assert_declared_catalog(
            as_reader, foreign_keys=[*FOREIGN_KEYS_IN_SCHEMA, ("ship_region", "refdata.regions", "code")]
        )
        assert as_reader["schema_description"] == "销售"
        assert as_reader == _catalog(dialect, admin, "sales")
        # Redshift's own key statements read the same catalog tables; no Redshift runs in a
        # container, so here they run on PostgreSQL, whose driver returns conkey / confkey
        # as lists the way Redshift's does. The composite key is paired by position, in key
        # order (Redshift's statements name a target by its table only).
        pk, fk, dropped = RedshiftDialect().fetch_constraint_details(reader, "sales", TABLES)
        assert pk == PRIMARY_KEYS
        assert sorted(fk["orders"]) == sorted([*FOREIGN_KEYS_IN_SCHEMA, ("ship_region", "regions", "code")])
        assert [pair for pair in fk["orders"] if pair[1] == "products"] == [
            ("region", "products", "region"),
            ("sku", "products", "sku"),
        ]
        assert dropped == {}
    finally:
        reader.close()
        admin.close()


def test_postgres_key_to_a_partitioned_table_is_read_once(postgres: Engine) -> None:
    admin = postgres.admin("postgres")
    execute_all(
        admin,
        [
            "CREATE SCHEMA part",
            "CREATE TABLE part.dim (k int, r text, PRIMARY KEY (k, r)) PARTITION BY LIST (r)",
            "CREATE TABLE part.dim_a PARTITION OF part.dim FOR VALUES IN ('a')",
            "CREATE TABLE part.dim_b PARTITION OF part.dim FOR VALUES IN ('b')",
            "CREATE TABLE part.fact (id int, k int, r text, PRIMARY KEY (id, r),"
            " FOREIGN KEY (k, r) REFERENCES part.dim (k, r)) PARTITION BY LIST (r)",
            "CREATE TABLE part.fact_a PARTITION OF part.fact FOR VALUES IN ('a')",
        ],
    )
    try:
        pk, fk, dropped = PostgresDialect().fetch_constraint_details(admin, "part", ["dim", "fact", "fact_a"])
    finally:
        admin.close()
    assert pk == {"dim": ["k", "r"], "fact": ["id", "r"], "fact_a": ["id", "r"]}
    # Not one key per partition of the target; the partition of the referencing table keeps its copy.
    assert fk == {
        "fact": [("k", "dim", "k"), ("r", "dim", "r")],
        "fact_a": [("k", "dim", "k"), ("r", "dim", "r")],
    }
    assert dropped == {}


def test_mysql_read_only_login_reads_keys_comments_and_views(mysql: Engine) -> None:
    reader_password = secrets.token_hex(16)
    admin = mysql.admin(None)  # type: ignore[arg-type]
    execute_all(
        admin,
        [
            "CREATE DATABASE refdata",
            "CREATE TABLE refdata.regions (code varchar(8) PRIMARY KEY)",
            "CREATE DATABASE sales",
            "CREATE TABLE sales.customers (id int PRIMARY KEY, name varchar(50) COMMENT '客户名') COMMENT = '客户'",
            "CREATE TABLE sales.products ("
            " sku varchar(20), region varchar(8), title varchar(50), PRIMARY KEY (region, sku))",
            "CREATE TABLE sales.orders ("
            " id int PRIMARY KEY, customer_id int, region varchar(8), sku varchar(20), ship_region varchar(8),"
            " FOREIGN KEY (customer_id) REFERENCES sales.customers (id),"
            " FOREIGN KEY (region, sku) REFERENCES sales.products (region, sku),"
            " FOREIGN KEY (ship_region) REFERENCES refdata.regions (code))",
            "CREATE VIEW sales.big_orders AS SELECT * FROM sales.orders WHERE id > 100",
            f"CREATE USER 'coa_reader'@'%' IDENTIFIED BY '{reader_password}'",
            "GRANT SELECT ON sales.* TO 'coa_reader'@'%'",
        ],
    )
    reader = mysql.connect("coa_reader", reader_password, "sales")
    try:
        dialect = MySqlDialect()
        as_reader = _catalog(dialect, reader, "sales")
        # A view's comment is not the word MySQL puts there, and the key into the other
        # database names it (the login holds nothing on refdata and still reads the key).
        _assert_declared_catalog(
            as_reader, foreign_keys=[*FOREIGN_KEYS_IN_SCHEMA, ("ship_region", "refdata.regions", "code")]
        )
        assert as_reader == _catalog(dialect, admin, "sales")
    finally:
        reader.close()
        admin.close()


def test_sql_server_read_only_login_reads_keys_comments_and_views(sqlserver: Engine) -> None:
    """The keys come from the sys catalog views, which a login with only SELECT reads."""
    database, login = f"retail_{secrets.token_hex(4)}", f"coa_reader_{secrets.token_hex(4)}"
    reader_password = f"Rr1!{secrets.token_hex(12)}"
    master = sqlserver.admin("master")
    execute_all(master, [f"CREATE DATABASE {database}", f"CREATE LOGIN {login} WITH PASSWORD = '{reader_password}'"])
    master.close()
    admin = sqlserver.admin(database)
    execute_all(
        admin,
        [
            f"CREATE USER {login} FOR LOGIN {login}",
            "EXEC('CREATE SCHEMA refdata')",
            "EXEC('CREATE SCHEMA sales')",
            "CREATE TABLE refdata.regions (code varchar(8) PRIMARY KEY)",
            "CREATE TABLE sales.customers (id int PRIMARY KEY, name nvarchar(50))",
            "EXEC sp_addextendedproperty 'MS_Description', N'客户', 'SCHEMA', 'sales', 'TABLE', 'customers'",
            "EXEC sp_addextendedproperty"
            " 'MS_Description', N'客户名', 'SCHEMA', 'sales', 'TABLE', 'customers', 'COLUMN', 'name'",
            "CREATE TABLE sales.products (sku varchar(20) NOT NULL, region varchar(8) NOT NULL, title nvarchar(50),"
            " CONSTRAINT pk_products PRIMARY KEY (region, sku))",
            "CREATE TABLE sales.orders ("
            " id int PRIMARY KEY,"
            " customer_id int REFERENCES sales.customers (id),"
            " region varchar(8), sku varchar(20),"
            " ship_region varchar(8) REFERENCES refdata.regions (code),"
            " CONSTRAINT fk_orders_products FOREIGN KEY (region, sku) REFERENCES sales.products (region, sku))",
            "EXEC('CREATE VIEW sales.big_orders AS SELECT * FROM sales.orders WHERE id > 100')",
            f"GRANT SELECT ON SCHEMA::sales TO {login}",
        ],
    )
    reader = sqlserver.connect(login, reader_password, database)
    try:
        dialect = SqlServerDialect()
        as_reader = _catalog(dialect, reader, "sales")
        as_admin = _catalog(dialect, admin, "sales")
    finally:
        reader.close()
        admin.close()
    # The login holds nothing on refdata.regions, so the engine does not show it the
    # target of that key: dropped, and recorded on the column so that no other is guessed.
    unseen = {"orders": {"ship_region": "a table the data source's login cannot see"}}
    assert as_reader["dropped_foreign_keys"] == unseen
    as_reader["dropped_foreign_keys"] = {}
    _assert_declared_catalog(as_reader, foreign_keys=FOREIGN_KEYS_IN_SCHEMA)
    # The administrator sees the target, in its own schema.
    assert as_admin["foreign_keys"] == {
        "orders": sorted([*FOREIGN_KEYS_IN_SCHEMA, ("ship_region", "refdata.regions", "code")])
    }
    assert {key: as_reader[key] for key in ("tables", "views", "columns", "primary_keys", "descriptions")} == {
        key: as_admin[key] for key in ("tables", "views", "columns", "primary_keys", "descriptions")
    }
