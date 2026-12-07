"""The ledger must survive an in-place upgrade, not just a fresh create.

`conftest.py` points every test at a brand-new SQLite file, so `create_all` builds
each table with the current model columns and a missing `_migrate` entry is invisible.
These tests build a database the way a *deployed* box has one — tables that lack the
columns `_migrate` adds — and assert startup upgrades it instead of 500-ing later.
"""

import sqlalchemy as sa

from app.core import db as db_module
from app.core.db import Base, assert_no_schema_drift, schema_drift


def _engine(tmp_path, name="ledger.db"):
    return sa.create_engine(f"sqlite:///{tmp_path / name}")


def _added_columns() -> set[tuple[str, str]]:
    """(table, column) pairs the startup migration knows how to add, read off its own DDL.

    The statements are spelled out in the module — in `_migrate`, in a `_migrate_*` helper
    or in a table such a helper walks (`_CREATOR_COLUMN_DDL`) — so the module is scanned.
    """
    import inspect as py_inspect
    import re

    return set(re.findall(r"ALTER TABLE (\w+) ADD COLUMN (\w+)", py_inspect.getsource(db_module)))


def _indexes_on(engine, table, column) -> list[str]:
    return [
        index["name"]
        for index in sa.inspect(engine).get_indexes(table)
        if column in index["column_names"]
    ]


def test_migrate_declares_every_column_missing_from_an_older_table(tmp_path):
    """Drop each column `_migrate` handles, then prove `_migrate` puts it back.

    This is the round trip that a deployed upgrade performs.
    """
    engine = _engine(tmp_path)
    Base.metadata.create_all(bind=engine)
    pairs = _added_columns()
    # Never an empty round trip: with no entry left this test would pass and prove nothing.
    # When the last entry goes, say so here (and keep `test_schema_drift_names_the_missing_column`).
    assert pairs, "the startup migration adds no column: nothing to round-trip"

    # SQLite refuses to drop an indexed column, and a database predating the
    # column has neither it nor its index — so drop both.
    drops = [
        (table, column, _indexes_on(engine, table, column)) for table, column in sorted(pairs)
    ]
    # A composite index (agents.uq_agents_workspace_system_key spans workspace_id
    # and system_key) is reported for each of its columns — drop it once.
    dropped_indexes: set[str] = set()
    with engine.begin() as conn:
        for table, column, indexes in drops:
            for index in indexes:
                if index not in dropped_indexes:
                    conn.execute(sa.text(f"DROP INDEX {index}"))
                    dropped_indexes.add(index)
            conn.execute(sa.text(f"ALTER TABLE {table} DROP COLUMN {column}"))

    stale = schema_drift(engine)
    for table, column in pairs:
        assert column in stale.get(table, []), f"{table}.{column} was not dropped"

    db_module._migrate(engine)
    assert schema_drift(engine) == {}


def test_schema_drift_names_the_missing_column(tmp_path):
    engine = _engine(tmp_path)
    Base.metadata.create_all(bind=engine)
    with engine.begin() as conn:
        conn.execute(sa.text("ALTER TABLE agents DROP COLUMN registry_record_id"))

    assert schema_drift(engine) == {"agents": ["registry_record_id"]}

    try:
        assert_no_schema_drift(engine)
    except RuntimeError as exc:
        assert "agents" in str(exc) and "registry_record_id" in str(exc)
        assert "_migrate()" in str(exc)
    else:  # pragma: no cover - the guard must fire
        raise AssertionError("assert_no_schema_drift did not raise")


def test_a_fresh_database_has_no_drift(tmp_path):
    engine = _engine(tmp_path)
    Base.metadata.create_all(bind=engine)
    db_module._migrate(engine)
    assert_no_schema_drift(engine)


def test_migrate_is_idempotent(tmp_path):
    engine = _engine(tmp_path)
    Base.metadata.create_all(bind=engine)
    db_module._migrate(engine)
    db_module._migrate(engine)
    assert_no_schema_drift(engine)


# ── evaluation / optimization tables ─────────────────────────────────────

EVALUATION_TABLES = (
    # the tables the evaluation pages share with the upstream build
    "eval_datasets", "eval_runs", "eval_recommendations", "eval_pipelines",
    "online_eval_configs", "experiments", "runtime_canaries",
    # the tables this build adds
    "eval_evaluators", "eval_results", "online_samples", "config_bundles",
    "experiment_assignments",
)


def test_every_evaluation_table_is_workspace_scoped(tmp_path):
    engine = _engine(tmp_path)
    Base.metadata.create_all(bind=engine)
    live = set(sa.inspect(engine).get_table_names())
    for table in EVALUATION_TABLES:
        assert table in live, table
        assert table in db_module.WORKSPACE_SCOPED_TABLES, table
        columns = {c["name"] for c in sa.inspect(engine).get_columns(table)}
        assert "workspace_id" in columns, table
        assert _indexes_on(engine, table, "workspace_id"), f"{table} has no workspace index"
