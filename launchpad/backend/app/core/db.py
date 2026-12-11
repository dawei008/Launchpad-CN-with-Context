"""SQLAlchemy engine / session for the local ledger database."""

import json
import logging
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime

from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.pool import NullPool

from app.core.config import DATA_DIR, get_settings


class Base(DeclarativeBase):
    pass


DEFAULT_WORKSPACE_ID = "default"
# The largest integer SQLite stores. A client integer above it (an unbounded page offset,
# a revision, a journal id) would reach the driver and raise OverflowError — a 500 — so
# every integer query parameter the console accepts is bounded by it.
SQLITE_MAX_INT = 2**63 - 1

# Every table whose rows belong to one (account, region) environment. `users`,
# `workspaces`, `user_workspaces`, `announcements` and the video tables (`videos`,
# `video_catalog_seed`) are hub-global.
WORKSPACE_SCOPED_TABLES = (
    "agents",
    "deployments",
    "chat_sessions",
    "chat_messages",
    "chat_turn_events",  # per-turn event log of the Chat playground
    "replay_sessions",  # the sessions a replay sent its turns in, and who started it
    "api_credentials",  # a person's /v1 access credential, confirmed for one environment
    "channels",  # a chat channel in front of one Agent of the environment
    "jobs",
    "agent_name_claims",
    # --- the "generate an evaluation plan" wizard: one generation per Agent, its reviewed
    # plan revisions and the materialization of one of them ---
    "eval_plan_sources",
    "eval_asset_plans",
    "eval_asset_operations",
    "registry_records",
    "managed_memories",
    "managed_gateways",  # the account's gateways an administrator adopted
    "identity_providers",
    "user_token_revocations",
    "oauth_pending_sessions",
    "user_grants",
    "resource_creators",  # creators of AWS-only kinds (upstream #261)
    "spec_snapshots",  # upstream #277: one agent spec per publish
    # --- CN memory/KB ---
    "memory_stores",
    # --- end CN memory/KB ---
    # --- CN evaluation / optimization ---
    "eval_datasets",
    "eval_runs",
    "eval_recommendations",
    "eval_pipelines",
    "online_eval_configs",
    "experiments",
    "runtime_canaries",
    "eval_evaluators",
    "eval_results",
    "online_samples",
    "config_bundles",
    "experiment_assignments",
    # --- end CN evaluation / optimization ---
    # --- self-hosted Policy ---
    "policy_engines",
    "policies",
    "policy_versions",
    "policy_settings",
    "policy_changes",
    "policy_decisions",
    "eval_token_files",  # an eval / canary job's tokens.json record
    # --- end self-hosted Policy ---
    # --- model registry: the per-workspace enable flags; the registry itself
    # (`model_providers`, `models`, `model_catalog_changes`) is hub-global ---
    "workspace_model_settings",
    # --- end model registry ---
)

# ── local Registry search index ───────────────────────────────────────
# A standalone FTS5 table mirrored from `registry_records` by triggers. The triggers
# deliberately name no `workspace_id`: SQLite refuses to drop a column a trigger
# references, and `tests/test_ledger_migration.py` drops every migrated column.
_REGISTRY_FTS_DDL = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS registry_records_fts USING fts5("
    "record_id UNINDEXED, name, description, search_text, tokenize='unicode61')"
)
_REGISTRY_FTS_TRIGGERS = (
    "CREATE TRIGGER IF NOT EXISTS registry_records_ai AFTER INSERT ON registry_records BEGIN "
    "INSERT INTO registry_records_fts(record_id, name, description, search_text) "
    "VALUES (new.id, new.name, new.description, new.search_text); END",
    "CREATE TRIGGER IF NOT EXISTS registry_records_ad AFTER DELETE ON registry_records BEGIN "
    "DELETE FROM registry_records_fts WHERE record_id = old.id; END",
    "CREATE TRIGGER IF NOT EXISTS registry_records_au AFTER UPDATE OF name, description, "
    "search_text ON registry_records BEGIN "
    "DELETE FROM registry_records_fts WHERE record_id = old.id; "
    "INSERT INTO registry_records_fts(record_id, name, description, search_text) "
    "VALUES (new.id, new.name, new.description, new.search_text); END",
)
# ── a chat channel's binding record is append-only ───────────────────────────────────
# `channel_binding_events` says who was bound to which sender, when, and when and why it
# ended (`docs/cn/interfaces/channels.md` §5). The ledger itself refuses to change or
# delete a row, whoever asks: an ORM `db.delete(row)`, an assignment to a row that was
# read, an insert that replaces, a statement in a script outside `app/`. The triggers name
# no column (SQLite refuses to drop a column a trigger references, see above).
CHANNEL_RECORD_TRIGGERS = (
    "CREATE TRIGGER IF NOT EXISTS channel_binding_events_no_update BEFORE UPDATE ON "
    "channel_binding_events BEGIN "
    "SELECT RAISE(ABORT, 'channel_binding_events is append-only'); END",
    "CREATE TRIGGER IF NOT EXISTS channel_binding_events_no_delete BEFORE DELETE ON "
    "channel_binding_events BEGIN "
    "SELECT RAISE(ABORT, 'channel_binding_events is append-only'); END",
    # `REPLACE INTO` / `INSERT OR REPLACE` deletes the row in its way and inserts another,
    # and SQLite fires no delete trigger for that (only with recursive triggers on, a
    # setting of the connection). So an insert over a row that exists is refused itself.
    # An ordinary insert — with or without an id — is not in any row's way.
    "CREATE TRIGGER IF NOT EXISTS channel_binding_events_no_replace BEFORE INSERT ON "
    "channel_binding_events WHEN EXISTS "
    "(SELECT 1 FROM channel_binding_events WHERE rowid = NEW.rowid) BEGIN "
    "SELECT RAISE(ABORT, 'channel_binding_events is append-only'); END",
)
_REGISTRY_FTS_BACKFILL = (
    "INSERT INTO registry_records_fts(record_id, name, description, search_text) "
    "SELECT id, name, description, search_text FROM registry_records"
)


def _make_engine():
    settings = get_settings()
    url = make_url(settings.database_url)
    is_sqlite = url.get_backend_name() == "sqlite"
    is_file_sqlite = is_sqlite and url.database not in (None, "", ":memory:")
    if is_sqlite:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
    if is_file_sqlite:
        return create_engine(
            settings.database_url,
            connect_args={"check_same_thread": False},
            # SQLAlchemy 2 defaults file SQLite databases to QueuePool(5+10). A
            # burst of sync FastAPI requests can consume that fixed pool and
            # block every worker for 30 seconds. SQLite connections are cheap
            # and request sessions already close deterministically, so avoid
            # the artificial cap and close each DBAPI connection per session.
            poolclass=NullPool,
        )
    if is_sqlite:
        return create_engine(
            settings.database_url,
            connect_args={"check_same_thread": False},
        )
    return create_engine(settings.database_url)


engine = _make_engine()
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# Every module that declares a ``Base`` table. ``create_all`` only knows the models
# that have been imported, and the API process happens to import all of them before
# ``init_db`` (app.main pulls in every router); the bootstrap CLI does not. With only
# ``app.models.ledger`` loaded its registry stage would create a ledger without the other
# tables, and a later stage that finds the local backend installed skips ``init_db``
# and seeds into a ledger missing its table (``no such table``). ``init_db``
# therefore imports this list itself;
# ``tests/test_ledger_model_modules.py`` fails when a new ``class X(Base)`` module is
# missing here. Lazy (inside the function): the model modules import ``Base`` from
# this module, so a top-level import would be circular.
MODEL_MODULES: tuple[str, ...] = (
    "app.models.ledger",
    "app.evaluation.plan.models",
    "app.models.announcement",
    "app.models.video",
    "app.evaluation.models",
    "app.optimization.models",
    "app.models.policy",
    "app.models.model_registry",
)


def import_model_modules() -> None:
    """Load every ``Base`` model module so ``Base.metadata`` is complete."""
    import importlib

    for name in MODEL_MODULES:
        importlib.import_module(name)


def init_db(bind=None) -> None:
    """Bring the ledger up to the models and seed the default workspace.

    ``bind`` defaults to the process engine; tests pass an upgrade candidate so
    they exercise this exact sequence rather than a copy of it. The full model set
    is imported here first, so a CLI entry point (scripts/bootstrap.py) that never
    imports the API app still creates every table.
    """
    bind = bind if bind is not None else engine
    import_model_modules()
    Base.metadata.create_all(bind=bind)
    _migrate(bind)
    # Seeding after the drift check so a database that is behind the models is
    # never left half-migrated *and* half-seeded.
    assert_no_schema_drift(bind)
    _seed_default_workspace(bind)
    # Hub-global video directory: a one-time import of the bundled manifest (empty in the
    # CN build); later restarts never overwrite administrator changes.
    from app.services.videos import seed_bundled_catalog

    seed_bundled_catalog(bind)
    assert_every_row_has_a_workspace(bind)


def schema_drift(bind) -> dict[str, list[str]]:
    """Model columns missing from the live database, per table.

    `create_all` only creates tables that do not exist yet, so a column added to a
    model is invisible to an **existing** ledger until `_migrate` adds it. Forgetting
    that entry is silent in the hermetic suite (every test DB is freshly created) and
    surfaces in production as a 500 on whichever request first selects the column.
    This turns that class of mistake into one legible failure.
    """
    from sqlalchemy import inspect

    inspector = inspect(bind)
    live_tables = set(inspector.get_table_names())
    drift: dict[str, list[str]] = {}
    for name, table in Base.metadata.tables.items():
        if name not in live_tables:
            continue  # create_all handles a table that does not exist at all
        live_columns = {c["name"] for c in inspector.get_columns(name)}
        missing = [c.name for c in table.columns if c.name not in live_columns]
        if missing:
            drift[name] = missing
    return drift


def assert_no_schema_drift(bind) -> None:
    drift = schema_drift(bind)
    if not drift:
        return
    lines = [
        f"  ALTER TABLE {table} ADD COLUMN {column} ...;"
        for table, columns in sorted(drift.items())
        for column in columns
    ]
    raise RuntimeError(
        "ledger schema is behind the models — add the column(s) to `_migrate()` in "
        "app/core/db.py so existing databases are upgraded on startup:\n"
        + "\n".join(lines)
    )


def _migrate(bind) -> None:
    """Additive column migrations for the local SQLite ledger (no Alembic).

    Every column added to a model after its table shipped needs an entry here, or
    `assert_no_schema_drift` fails startup. Keep the statements idempotent.
    """
    from sqlalchemy import inspect, text

    # One entry per column: (table, column, the statement that adds it).
    added_columns: tuple[tuple[str, str, str], ...] = (
        ("models", "documents",
         "ALTER TABLE models ADD COLUMN documents BOOLEAN NOT NULL DEFAULT 0"),
        ("policy_gateway_attachments", "data_key_arn",
         "ALTER TABLE policy_gateway_attachments ADD COLUMN data_key_arn VARCHAR(256)"),
        ("policy_gateway_attachments", "data_key_at",
         "ALTER TABLE policy_gateway_attachments ADD COLUMN data_key_at DATETIME"),
    )
    inspector = inspect(bind)
    for table, column, ddl in added_columns:
        if table in inspector.get_table_names():
            existing = {c["name"] for c in inspector.get_columns(table)}
            if column not in existing:
                with bind.begin() as conn:
                    conn.execute(text(ddl))
    _migrate_system_key_index(bind)
    _migrate_identity_indexes(bind)
    _migrate_managed_memories_index(bind)
    _migrate_managed_gateways_index(bind)
    _migrate_registry_records_index(bind)
    _migrate_registry_search_index(bind)
    # --- CN memory/KB ---
    _migrate_memory_stores_index(bind)
    _migrate_policy_indexes(bind)
    # --- end CN memory/KB ---
    # --- CN evaluation / optimization ---
    _migrate_evaluation_indexes(bind)
    # --- end CN evaluation / optimization ---
    _migrate_model_registry_indexes(bind)
    # --- creators + API key lifecycle (upstream #259 / #261) ---
    _migrate_creator_columns(bind)
    _migrate_resource_creators_index(bind)
    # --- end creators ---
    _migrate_a2a_record_creators(bind)  # after the creator columns exist
    _migrate_channel_record_triggers(bind)


def _migrate_channel_record_triggers(bind) -> None:
    """The triggers that make `channel_binding_events` append-only. Made with every
    start (idempotent): a ledger whose table was created by a release without them gets
    them here."""
    from sqlalchemy import inspect, text

    if "channel_binding_events" not in set(inspect(bind).get_table_names()):
        return
    with bind.begin() as conn:
        for ddl in CHANNEL_RECORD_TRIGGERS:
            conn.execute(text(ddl))


# Every table that records its creator (`app.services.creators`): the two columns are
# added additively; the index on `created_by` is what the visibility clause and the
# creator-or-admin gates filter on. Spelled out per table (not generated) because
# `tests/test_ledger_migration.py` reads the (table, column) pairs off this source.
_CREATOR_COLUMN_DDL: dict[str, dict[str, str]] = {
    # `created_by` is in the table already (VARCHAR(64)), so only the display column is
    # added; the re-point below turns a user name in it into the ownership key
    "model_providers": {
        "created_by": "ALTER TABLE model_providers ADD COLUMN created_by VARCHAR(64)",
        "created_by_name": (
            "ALTER TABLE model_providers ADD COLUMN created_by_name VARCHAR(64)"
        ),
    },
    "agents": {
        "created_by": "ALTER TABLE agents ADD COLUMN created_by VARCHAR(32)",
        "created_by_name": "ALTER TABLE agents ADD COLUMN created_by_name VARCHAR(64)",
    },
    "chat_sessions": {
        "created_by": "ALTER TABLE chat_sessions ADD COLUMN created_by VARCHAR(32)",
        "created_by_name": "ALTER TABLE chat_sessions ADD COLUMN created_by_name VARCHAR(64)",
    },
    "managed_memories": {
        "created_by": "ALTER TABLE managed_memories ADD COLUMN created_by VARCHAR(32)",
        "created_by_name": (
            "ALTER TABLE managed_memories ADD COLUMN created_by_name VARCHAR(64)"
        ),
    },
    "memory_stores": {
        "created_by": "ALTER TABLE memory_stores ADD COLUMN created_by VARCHAR(32)",
        "created_by_name": "ALTER TABLE memory_stores ADD COLUMN created_by_name VARCHAR(64)",
    },
    "identity_providers": {
        "created_by": "ALTER TABLE identity_providers ADD COLUMN created_by VARCHAR(32)",
        "created_by_name": (
            "ALTER TABLE identity_providers ADD COLUMN created_by_name VARCHAR(64)"
        ),
    },
    "eval_datasets": {
        "created_by": "ALTER TABLE eval_datasets ADD COLUMN created_by VARCHAR(32)",
        "created_by_name": "ALTER TABLE eval_datasets ADD COLUMN created_by_name VARCHAR(64)",
    },
    "eval_runs": {
        "created_by": "ALTER TABLE eval_runs ADD COLUMN created_by VARCHAR(32)",
        "created_by_name": "ALTER TABLE eval_runs ADD COLUMN created_by_name VARCHAR(64)",
    },
    "online_eval_configs": {
        "created_by": "ALTER TABLE online_eval_configs ADD COLUMN created_by VARCHAR(32)",
        "created_by_name": (
            "ALTER TABLE online_eval_configs ADD COLUMN created_by_name VARCHAR(64)"
        ),
    },
    "eval_pipelines": {
        "created_by": "ALTER TABLE eval_pipelines ADD COLUMN created_by VARCHAR(32)",
        "created_by_name": "ALTER TABLE eval_pipelines ADD COLUMN created_by_name VARCHAR(64)",
    },
    "eval_evaluators": {
        "created_by": "ALTER TABLE eval_evaluators ADD COLUMN created_by VARCHAR(32)",
        "created_by_name": (
            "ALTER TABLE eval_evaluators ADD COLUMN created_by_name VARCHAR(64)"
        ),
    },
    "experiments": {
        "created_by": "ALTER TABLE experiments ADD COLUMN created_by VARCHAR(32)",
        "created_by_name": "ALTER TABLE experiments ADD COLUMN created_by_name VARCHAR(64)",
    },
    "runtime_canaries": {
        "created_by": "ALTER TABLE runtime_canaries ADD COLUMN created_by VARCHAR(32)",
        "created_by_name": (
            "ALTER TABLE runtime_canaries ADD COLUMN created_by_name VARCHAR(64)"
        ),
    },
    # local registry records (MCP servers / skills) gate PUT / reimport / DELETE
    # on their creator; a row without a creator keeps NULL (an administrator's).
    "registry_records": {
        "created_by": "ALTER TABLE registry_records ADD COLUMN created_by VARCHAR(32)",
        "created_by_name": (
            "ALTER TABLE registry_records ADD COLUMN created_by_name VARCHAR(64)"
        ),
    },
}

# The tables whose `created_by` can hold a USER NAME instead of an account id (access
# keys, managed memories, the self-hosted stores, identity Connections): re-pointed once.
_LEGACY_USERNAME_CREATOR_TABLES = (
    "managed_memories",
    "memory_stores",
    "identity_providers",
    # `model_providers.created_by` can hold the journal ACTOR (a user name; `system` from
    # the seed): re-pointed to `users.id` the same way, the seed / bootstrap actors
    # recording no creator (`_LEGACY_CREATOR_SKIP`)
    "model_providers",
)
#: per table above, the `created_by` values that record NO creator (default: the empty string)
_LEGACY_CREATOR_SKIP: dict[str, tuple[str, ...]] = {
    "model_providers": ("", "system", "bootstrap"),
}
# `agents.owner` sentinels that never named a console account: the column's
# default, the system-preset stamp and the discovered-runtime stamp.
_AGENT_OWNER_SENTINELS = ("river", "system", "aws-discovery", "")


class _RawExecutor:
    """`conn.execute(text(...), params)` over a DBAPI cursor — what `_ddl_transaction`
    hands out on SQLite, so the migration body reads the same on both paths."""

    def __init__(self, cursor) -> None:
        self._cursor = cursor

    def execute(self, clause, params=None):
        return self._cursor.execute(str(clause), params or {})


@contextmanager
def _ddl_transaction(bind):
    """ONE transaction that includes the DDL. pysqlite's legacy transaction control
    commits implicitly before an ALTER TABLE, so `bind.begin()` cannot make
    "ADD COLUMN + re-point" atomic on SQLite: a crash after the ADD would leave the
    table half-upgraded. On SQLite the transaction is driven by hand on a raw
    connection in autocommit mode (explicit BEGIN / COMMIT / ROLLBACK — SQLite's DDL is
    transactional); any other backend gets the engine's ordinary transaction."""
    if bind.dialect.name != "sqlite":
        with bind.begin() as conn:
            yield conn
        return
    raw = bind.raw_connection()
    try:
        dbapi = raw.driver_connection
        previous = dbapi.isolation_level
        dbapi.isolation_level = None  # autocommit: no implicit BEGIN/COMMIT by the driver
        cursor = dbapi.cursor()
        try:
            cursor.execute("BEGIN")
            try:
                yield _RawExecutor(cursor)
            except BaseException:
                cursor.execute("ROLLBACK")
                raise
            cursor.execute("COMMIT")
        finally:
            cursor.close()
            dbapi.isolation_level = previous
    finally:
        raw.close()


def _migrate_a2a_record_creators(bind) -> None:
    """An agent's catalogue record is its agent's creator's. An A2A record without a
    creator (`registry_records.created_by` is NULL) reads 「创建者 —」: stamp the ones in
    the ledger from the agent that owns them — only what is positively that: an A2A record
    an `agents` row names as its `registry_record_id`, the agent with a recorded creator,
    the record with none.
    Idempotent; a ledger without the tables or the columns is left alone."""
    from sqlalchemy import inspect, text

    inspector = inspect(bind)
    tables = set(inspector.get_table_names())
    if not {"agents", "registry_records"} <= tables:
        return
    agent_columns = {c["name"] for c in inspector.get_columns("agents")}
    record_columns = {c["name"] for c in inspector.get_columns("registry_records")}
    if not ({"registry_record_id", "created_by", "created_by_name"} <= agent_columns
            and {"record_type", "created_by", "created_by_name"} <= record_columns):
        return
    owner = (
        "FROM agents WHERE agents.registry_record_id = registry_records.id "
        "AND agents.created_by IS NOT NULL ORDER BY agents.id LIMIT 1"
    )
    with bind.begin() as conn:
        conn.execute(text(
            "UPDATE registry_records SET "  # noqa: S608 — fixed text, no input
            f"created_by_name = (SELECT agents.created_by_name {owner}), "
            f"created_by = (SELECT agents.created_by {owner}) "
            "WHERE record_type = 'A2A' AND created_by IS NULL "
            f"AND EXISTS (SELECT 1 {owner})"
        ))


def _migrate_creator_columns(bind) -> None:
    """The creator of every user-managed resource (`app.services.creators`):
    `created_by` (`users.id`, indexed) and `created_by_name` (display) on every table
    in `_CREATOR_COLUMN_DDL`. Existing rows keep NULL (a row without a creator has an
    unknown one and is never backfilled), with two exceptions that run once:

    * in the five `_LEGACY_USERNAME_CREATOR_TABLES` a `created_by` that holds a **user
      name**: the name moves to `created_by_name` (`""` → NULL) and `created_by`
      becomes the matching `users.id` (case-insensitive on `users.username_key`), NULL
      when no account has that name (the config admin / auth-disabled operator, a
      deleted account), and NULL for an adopted managed memory, which existed before it
      was adopted and so has no owner (upstream #261);
    * `agents.owner` (a user name column) is copied the same
      way — its sentinels (`river` default, `system`, `aws-discovery`) record no creator
      — and the column is then DROPPED.

    Atomicity: per table the ADD COLUMN(s), the re-point and, for
    `agents`, the owner copy + DROP run in ONE transaction, so a crash can never leave
    `created_by_name` present with usernames still sitting in `created_by` (which
    every creator check would read as deleted accounts). The re-point is also
    data-driven rather than gated on "the column was just added": it touches exactly the
    rows that carry a user name and no display name, so a ledger that was left
    half-migrated by any other means is finished on the next start, and a second start
    is a no-op. The agents copy is gated on the `owner` column still existing.
    """
    from sqlalchemy import inspect, text

    inspector = inspect(bind)
    live_tables = set(inspector.get_table_names())
    for table, columns in _CREATOR_COLUMN_DDL.items():
        if table not in live_tables:
            continue
        existing = {c["name"] for c in inspector.get_columns(table)}
        with _ddl_transaction(bind) as conn:
            for column, ddl in columns.items():
                if column not in existing:
                    conn.execute(text(ddl))
            if table in _LEGACY_USERNAME_CREATOR_TABLES:
                _repoint_username_creator(conn, table, "created_by", "users" in live_tables,
                                          skip=_LEGACY_CREATOR_SKIP.get(table, ("",)),
                                          adopted_without_owner=(table == "managed_memories"))
            if table == "agents" and "owner" in existing:
                _repoint_username_creator(conn, "agents", "owner", "users" in live_tables,
                                          skip=_AGENT_OWNER_SENTINELS)
                conn.execute(text("ALTER TABLE agents DROP COLUMN owner"))
            conn.execute(
                text(
                    f"CREATE INDEX IF NOT EXISTS ix_{table}_created_by "
                    f"ON {table} (created_by)"
                )
            )


def _repoint_username_creator(
    conn, table: str, source: str, has_users: bool, *,
    skip: tuple[str, ...] = ("",), adopted_without_owner: bool = False,
) -> None:
    """Rows of `table` that carry a user name in `source` and have no
    `created_by_name` yet: `source` → `created_by_name` (values in `skip` record no
    name), `created_by` ← the account id with that username, NULL when none. Runs on
    the caller's connection (one transaction per table); a row that carries a
    display name is never touched."""
    from sqlalchemy import text

    pending = [
        row[0] for row in conn.execute(text(
            f"SELECT rowid FROM {table} "  # noqa: S608
            f"WHERE {source} IS NOT NULL AND created_by_name IS NULL"
        ))
    ]
    placeholders = ", ".join(f":s{i}" for i in range(len(skip)))
    skip_params = {f"s{i}": value for i, value in enumerate(skip)}
    for chunk_start in range(0, len(pending), 500):
        chunk = pending[chunk_start:chunk_start + 500]
        ids = ", ".join(f":r{i}" for i in range(len(chunk)))
        params = {f"r{i}": rowid for i, rowid in enumerate(chunk)}
        conn.execute(
            text(
                f"UPDATE {table} SET created_by_name = {source} "  # noqa: S608
                f"WHERE rowid IN ({ids}) AND {source} NOT IN ({placeholders})"
            ),
            {**params, **skip_params},
        )
        if has_users:
            conn.execute(
                text(
                    f"UPDATE {table} SET created_by = ("  # noqa: S608
                    "SELECT u.id FROM users u "
                    f"WHERE u.username_key = lower({table}.created_by_name)) "
                    f"WHERE rowid IN ({ids})"
                ),
                params,
            )
        else:
            conn.execute(
                text(f"UPDATE {table} SET created_by = NULL WHERE rowid IN ({ids})"),  # noqa: S608
                params,
            )
        if adopted_without_owner:
            conn.execute(
                text(
                    f"UPDATE {table} SET created_by = NULL "  # noqa: S608
                    f"WHERE rowid IN ({ids}) AND origin = 'adopted'"
                ),
                params,
            )


def _migrate_resource_creators_index(bind) -> None:
    """The unique (workspace, kind, resource) index of `resource_creators`: a
    retried record of the same resource leaves one row. `create_all` builds it
    with the table; this keeps a ledger whose table lost it honest."""
    from sqlalchemy import inspect, text

    if "resource_creators" not in inspect(bind).get_table_names():
        return
    with bind.begin() as conn:
        conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_resource_creators_workspace_kind_resource "
                "ON resource_creators (workspace_id, kind, resource_id)"
            )
        )


def _migrate_model_registry_indexes(bind) -> None:
    """The model registry's indexes: the unique `(workspace_id, model_id)`
    flag index on `workspace_model_settings`, `models(provider_id)`,
    `models(kind, enabled)` and `model_catalog_changes(created_at)`. All IF NOT EXISTS."""
    from sqlalchemy import inspect, text

    indexes = {
        "workspace_model_settings": (
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_workspace_model_settings_workspace_model "
            "ON workspace_model_settings (workspace_id, model_id)"
        ),
        "models": (
            "CREATE INDEX IF NOT EXISTS ix_models_kind_enabled ON models (kind, enabled)"
        ),
        "model_catalog_changes": (
            "CREATE INDEX IF NOT EXISTS ix_model_catalog_changes_created_at "
            "ON model_catalog_changes (created_at)"
        ),
    }
    live_tables = set(inspect(bind).get_table_names())
    for table, ddl in indexes.items():
        if table in live_tables:
            with bind.begin() as conn:
                conn.execute(text(ddl))
    if "models" in live_tables:
        with bind.begin() as conn:
            conn.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_models_provider_id ON models (provider_id)"))


# --- CN evaluation / optimization ---
def _migrate_evaluation_indexes(bind) -> None:
    """The unique indexes of the CN evaluation tables: `create_all` builds them with a
    fresh table; this keeps a ledger whose table lost one honest."""
    from sqlalchemy import inspect, text

    indexes = {
        "eval_evaluators": (
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_eval_evaluators_workspace_name "
            "ON eval_evaluators (workspace_id, name)"
        ),
        "online_samples": (
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_online_samples_config_session_segment "
            "ON online_samples (config_id, session_id, segment)"
        ),
        "experiment_assignments": (
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_experiment_assignments_owner_session "
            "ON experiment_assignments (owner_id, session_id)"
        ),
    }
    live_tables = set(inspect(bind).get_table_names())
    for table, ddl in indexes.items():
        if table in live_tables:
            with bind.begin() as conn:
                conn.execute(text(ddl))
# --- end CN evaluation / optimization ---


def _migrate_identity_indexes(bind) -> None:
    """The unique indexes of the identity tables. `create_all` builds them
    with a fresh table; this keeps a ledger whose table lost one honest."""
    from sqlalchemy import inspect, text

    indexes = {
        "identity_providers": (
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_identity_providers_ws_kind_name "
            "ON identity_providers (workspace_id, kind, name)"
        ),
        "user_token_revocations": (
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_user_token_revocations_ws_provider_user "
            "ON user_token_revocations (workspace_id, provider, user_id)"
        ),
        "oauth_pending_sessions": (
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_oauth_pending_sessions_session_uri "
            "ON oauth_pending_sessions (workspace_id, session_uri)"
        ),
        "user_grants": (
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_user_grants_ws_user_provider_agent "
            "ON user_grants (workspace_id, user_id, provider, agent_id)"
        ),
    }
    live_tables = set(inspect(bind).get_table_names())
    for table, ddl in indexes.items():
        if table in live_tables:
            with bind.begin() as conn:
                conn.execute(text(ddl))


def _migrate_managed_memories_index(bind) -> None:
    """The unique (workspace, memory) index behind memory ownership:
    an adopt racing a create of the same id leaves one row. `create_all` builds it
    with the table; this keeps a ledger whose table lost it honest."""
    from sqlalchemy import inspect, text

    if "managed_memories" not in inspect(bind).get_table_names():
        return
    with bind.begin() as conn:
        conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_managed_memories_workspace_memory "
                "ON managed_memories (workspace_id, memory_id)"
            )
        )


def _migrate_managed_gateways_index(bind) -> None:
    """The unique (workspace, gateway) index behind gateway ownership
    (`services/gateway_ownership.py`): two administrators adopting the same gateway leave
    one row. `create_all` builds it with the table; this keeps a ledger whose table lost
    it honest."""
    from sqlalchemy import inspect, text

    if "managed_gateways" not in inspect(bind).get_table_names():
        return
    with bind.begin() as conn:
        conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_managed_gateways_workspace_gateway "
                "ON managed_gateways (workspace_id, gateway_id)"
            )
        )


# --- CN memory/KB ---
def _migrate_memory_stores_index(bind) -> None:
    """The unique (workspace, memory) index of the self-hosted Memory ledger:
    mirrors `_migrate_managed_memories_index` — `create_all` builds it with a fresh
    table; this keeps a ledger whose table lacks the index honest."""
    from sqlalchemy import inspect, text

    if "memory_stores" not in inspect(bind).get_table_names():
        return
    with bind.begin() as conn:
        conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_memory_stores_workspace_memory "
                "ON memory_stores (workspace_id, memory_id)"
            )
        )
# --- end CN memory/KB ---


def _migrate_policy_indexes(bind) -> None:
    """The unique indexes of the self-hosted Policy tables: `(workspace_id, name)`
    on `policies`, `(workspace_id)` on `policy_settings` and `(policy_id, version)` on
    `policy_versions`. `create_all` builds
    them with a fresh table; this keeps a ledger whose table lost one honest."""
    from sqlalchemy import inspect, text

    indexes = {
        "policies": (
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_policies_engine_name "
            "ON policies (engine_id, name)"
        ),
        "policy_settings": (
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_policy_settings_workspace "
            "ON policy_settings (workspace_id)"
        ),
        "policy_engines": (
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_policy_engines_workspace_name "
            "ON policy_engines (workspace_id, name)"
        ),
    }
    # The engine / gateway lookups on tables that exist already (create_all
    # builds them only with a fresh table; a missing index is slower, never wrong)
    lookups = {
        "policies": "CREATE INDEX IF NOT EXISTS ix_policies_engine_id ON policies (engine_id)",
        "policy_changes": ("CREATE INDEX IF NOT EXISTS ix_policy_changes_engine_id "
                           "ON policy_changes (engine_id)"),
        "policy_decisions": ("CREATE INDEX IF NOT EXISTS ix_policy_decisions_gateway_id "
                             "ON policy_decisions (gateway_id)"),
    }
    indexes["policy_versions"] = (
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_policy_versions_policy_version "
        "ON policy_versions (policy_id, version)"
    )
    live_tables = set(inspect(bind).get_table_names())
    for table, ddl in indexes.items():
        if table in live_tables:
            with bind.begin() as conn:
                conn.execute(text(ddl))
    for table, ddl in lookups.items():
        if table in live_tables:
            with bind.begin() as conn:
                conn.execute(text(ddl))


def _migrate_registry_records_index(bind) -> None:
    """The unique (workspace, name, record_version) index of the local Registry.
    `create_all` builds it with a fresh table; this keeps a ledger whose table lost it
    honest."""
    from sqlalchemy import inspect, text

    if "registry_records" not in inspect(bind).get_table_names():
        return
    with bind.begin() as conn:
        conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_registry_records_ws_name_version "
                "ON registry_records (workspace_id, name, record_version)"
            )
        )
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_registry_records_ws_type_status "
                "ON registry_records (workspace_id, record_type, status)"
            )
        )


def _migrate_registry_search_index(bind) -> None:
    """FTS5 side table + sync triggers for the local Registry. Idempotent; backfills
    from `registry_records` the one time it creates the table. A SQLite build without
    the FTS5 module gets a warning and no table — `services/registry_local.py` then
    searches with LIKE (`fts_index_present()` is how it finds out)."""
    from sqlalchemy import inspect, text
    from sqlalchemy.exc import OperationalError

    tables = set(inspect(bind).get_table_names())
    if "registry_records" not in tables:
        return
    fresh = "registry_records_fts" not in tables
    try:
        with bind.begin() as conn:
            conn.execute(text(_REGISTRY_FTS_DDL))
    except OperationalError as exc:
        if "fts5" in str(exc).lower():
            logging.getLogger("launchpad").warning(
                "SQLite has no FTS5 module — registry search falls back to LIKE"
            )
            return
        raise
    with bind.begin() as conn:
        for ddl in _REGISTRY_FTS_TRIGGERS:
            conn.execute(text(ddl))
        if fresh:
            conn.execute(text(_REGISTRY_FTS_BACKFILL))


def _migrate_system_key_index(bind) -> None:
    """The partial unique index that arbitrates concurrent preset installs, on
    `(workspace_id, system_key)`. `create_all` builds it with a fresh table; this keeps a
    ledger whose table lost it honest."""
    from sqlalchemy import inspect, text

    if "agents" not in inspect(bind).get_table_names():
        return
    with bind.begin() as conn:
        conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_agents_workspace_system_key "
                "ON agents (workspace_id, system_key) "
                "WHERE system_key IS NOT NULL AND status != 'deleted'"
            )
        )


def unscoped_row_counts(bind) -> dict[str, int]:
    """Rows in per-environment tables that name no workspace, per table."""
    from sqlalchemy import inspect, text

    inspector = inspect(bind)
    live_tables = set(inspector.get_table_names())
    counts: dict[str, int] = {}
    for table in WORKSPACE_SCOPED_TABLES:
        if table not in live_tables:
            continue
        with bind.begin() as conn:
            found = conn.execute(
                text(f"SELECT COUNT(*) FROM {table} WHERE workspace_id IS NULL")  # noqa: S608
            ).scalar_one()
        if found:
            counts[table] = int(found)
    return counts


def assert_every_row_has_a_workspace(bind) -> None:
    """Fail startup on any row that belongs to no environment.

    Rows without a workspace are adopted once, when the `default` workspace is inserted
    (see `_seed_default_workspace`); after that a NULL means a write path forgot to stamp
    `workspace_id`, and such a
    row is invisible to every scoped query — it would silently disappear from the
    console instead of erroring. Repeating the adopting UPDATE on every startup
    would paper over exactly that bug, so this refuses to boot instead.
    """
    counts = unscoped_row_counts(bind)
    if not counts:
        return
    listed = ", ".join(f"{table}={count}" for table, count in sorted(counts.items()))
    raise RuntimeError(
        "ledger rows with no workspace_id: "
        f"{listed}. A write path is not stamping the workspace — find the insert "
        "for that table and give it the request's (or the parent row's) workspace."
    )


def _seed_default_workspace(bind) -> None:
    """Mirror settings onto the `default` workspace and adopt rows + users without one.

    The row is refreshed on every startup rather than seeded once: `make
    bootstrap` and later bootstrap steps rewrite `launchpad.yaml` *after* the first seed, so
    a frozen snapshot would keep serving a stale identity — a fresh clone would
    pin `account_id=""` forever and the real account would later arrive as a
    *second* workspace beside the bogus default. Settings therefore stays
    authoritative for `default` (and only `default`) until the console owns the
    row; non-default workspaces are row-authoritative from birth.

    Raw SQL on purpose: this module cannot import the models (they import `Base`
    from here). Idempotent — the mirror converges on settings, and the row
    adoption runs only on the insert (see below).
    """
    from sqlalchemy import inspect, text

    inspector = inspect(bind)
    live_tables = set(inspector.get_table_names())
    if "workspaces" not in live_tables:
        # `create_all` built nothing, which means `Base.metadata` was empty —
        # i.e. the model modules were never imported (the trap that makes an
        # out-of-process migration rehearsal silently skip the whole upgrade).
        raise RuntimeError(
            "`workspaces` is missing after create_all — import app.models.ledger "
            "(as app.main does) before calling init_db"
        )

    settings = get_settings()
    resources = settings.resources or {}
    # An empty resource map means bootstrap has not run (or its output was lost),
    # so the environment is registered but not usable — never claim "ready" for it.
    values = {
        "id": DEFAULT_WORKSPACE_ID,
        "name": "Default",
        "account_id": settings.account_id,
        "region": settings.region,
        "resources": json.dumps(resources),
        "bootstrap_status": "ready" if resources else "registered",
        # SQLAlchemy's SQLite DATETIME format, written directly because there is
        # no type coercion on a raw statement.
        "now": datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S.%f"),
    }
    with bind.begin() as conn:
        exists = conn.execute(
            text("SELECT 1 FROM workspaces WHERE id = :id"), {"id": DEFAULT_WORKSPACE_ID}
        ).first()
        if exists is None:
            conn.execute(
                text(
                    "INSERT INTO workspaces (id, name, account_id, region, role_arn,"
                    " external_id, bootstrap_status, resources, created_at, updated_at)"
                    " VALUES (:id, :name, :account_id, :region, NULL, NULL,"
                    " :bootstrap_status, :resources, :now, :now)"
                ),
                values,
            )
            # Accounts that exist when `default` is inserted reach this environment
            # already, so they are granted it rather than locked out of the console.
            # Deliberately only on the insert: repeating it
            # every startup would make a revoked grant come back.
            conn.execute(
                text(
                    "INSERT INTO user_workspaces (user_id, workspace_id, created_at)"
                    " SELECT id, :id, :now FROM users"
                ),
                values,
            )
            # Adopt every row without a workspace, once. Only on the insert branch:
            # repeating it on every startup would
            # silently absorb rows a *new* write path failed to stamp — the exact
            # bug `assert_every_row_has_a_workspace` exists to surface.
            for table in WORKSPACE_SCOPED_TABLES:
                if table not in live_tables:
                    continue
                conn.execute(
                    text(
                        f"UPDATE {table} SET workspace_id = :id "  # noqa: S608
                        "WHERE workspace_id IS NULL"
                    ),
                    {"id": DEFAULT_WORKSPACE_ID},
                )
        else:
            # name/role_arn/external_id are operator-owned, so the mirror leaves
            # them alone. If a second workspace already claimed this (account,
            # region) while default held a bogus identity, UNIQUE(account_id,
            # region) raises here and startup fails loudly — that conflict needs
            # an operator decision, not a silent winner.
            conn.execute(
                text(
                    "UPDATE workspaces SET account_id = :account_id, region = :region,"
                    " resources = :resources, bootstrap_status = :bootstrap_status,"
                    " updated_at = :now WHERE id = :id"
                ),
                values,
            )
