# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Shared SQL side-effect policy for onboarding and serve-time validation.

The metric and serve packages own their sqlglot parsers, while shared pure
helpers here keep statement shape and dangerous-operation decisions identical.
This avoids a metric being accepted during onboarding and rejected (or
executed) by the serve firewall later.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from functools import cache
from typing import Any

# Dangerous in every dialect. Most are PostgreSQL names, but a data source can
# expose user-defined functions under the same names; treating them as safe in
# another dialect would make the security policy depend on catalog contents.
#
# The first four groups are calls whose reads the statement's tree does not
# show: the argument is text, and the function uses it as a query, a table
# name, a file name or a connection string. No table or column check sees what
# they read, so they are refused for every caller. Names of whole families are
# in ``_ALWAYS_BLOCKED_PREFIXES`` below. How the list is kept:
# ``docs/cn/interfaces/sql-function-policy.md``.
_ALWAYS_BLOCKED_FUNCTIONS = frozenset(
    {
        # Run a query given as text.
        "connectby",
        "crosstab",
        "crosstab2",
        "crosstab3",
        "crosstab4",
        "crosstabn",
        "cursor_to_xml",
        "cursor_to_xmlschema",
        "query_export_to_s3",
        "query_to_xml",
        "query_to_xml_and_xmlschema",
        "query_to_xmlschema",
        "sp_execute_external_script",
        "sp_executesql",
        "ts_rewrite",
        "ts_stat",
        "xpath_table",
        "dblink",
        "dblink_exec",
        # Read a table, a schema, a database or a stored object named as text.
        "database_to_xml",
        "database_to_xml_and_xmlschema",
        "database_to_xmlschema",
        "get_raw_page",
        "lo_close",
        "lo_creat",
        "lo_create",
        "lo_from_bytea",
        "lo_get",
        "lo_open",
        "lo_put",
        "lo_truncate",
        "lo_truncate64",
        "lo_unlink",
        "loread",
        "lowrite",
        "pgrowlocks",
        "pgstatginindex",
        "pgstathashindex",
        "pgstatindex",
        "pgstattuple",
        "pgstattuple_approx",
        "schema_to_xml",
        "schema_to_xml_and_xmlschema",
        "schema_to_xmlschema",
        "table_import_from_s3",
        "table_to_xml",
        "table_to_xml_and_xmlschema",
        "table_to_xmlschema",
        # Read or write a file on the database host.
        "copy",
        "fn_dblog",
        "fn_dump_dblog",
        "fn_get_audit_file",
        "fn_get_audit_file_v2",
        "fn_trace_gettable",
        "fn_xe_file_target_read_file",
        "gen_dictionary_load",
        "lo_export",
        "lo_import",
        "load_file",
        "pg_ls_dir",
        "pg_read_binary_file",
        "pg_read_file",
        "pg_stat_file",
        # Open a connection out of the database.
        "dblink_connect",
        "dblink_connect_u",
        "dblink_disconnect",
        "http",
        "http_delete",
        "http_get",
        "http_head",
        "http_patch",
        "http_post",
        "http_put",
        "opendatasource",
        "openquery",
        "openrowset",
        "postgres_fdw_disconnect",
        "postgres_fdw_disconnect_all",
        "postgres_fdw_get_connections",
        "sp_invoke_external_rest_endpoint",
        # Read the server's configuration.
        "current_setting",
        # Report on the session, the server or the catalog: who is connected, from
        # where, to which database and version, what exists and who may do what.
        # No data question needs one, and each tells a caller about the source
        # behind the data domain. Clock functions (``now``, ``current_date``) are
        # not of this kind and stay.
        "acldefault",
        "aclexplode",
        "app_name",
        "applock_mode",
        "applock_test",
        "assemblyproperty",
        "col_description",
        "col_length",
        "col_name",
        "columnproperty",
        "connection_id",
        "connectionproperty",
        "context_info",
        "current_catalog",
        "current_database",
        "current_groups",
        "current_namespace",
        "current_query",
        "current_request_id",
        "current_role",
        "current_schema",
        "current_schemas",
        "current_transaction_id",
        "current_user",
        "current_user_id",
        "currval",
        "database",
        "database_principal_id",
        "databasepropertyex",
        "db_id",
        "db_name",
        "file_id",
        "file_idex",
        "file_name",
        "filegroup_id",
        "filegroup_name",
        "filegroupproperty",
        "fileproperty",
        "fn_builtin_permissions",
        "fn_my_permissions",
        "found_rows",
        "fulltextcatalogproperty",
        "fulltextserviceproperty",
        "get_filestream_transaction_context",
        "host_id",
        "host_name",
        "icu_version",
        "index_col",
        "indexkey_property",
        "indexproperty",
        "inet_client_addr",
        "inet_client_port",
        "inet_server_addr",
        "inet_server_port",
        "is_member",
        "is_rolemember",
        "is_srvrolemember",
        "last_user_query_id",
        "lastval",
        "makeaclitem",
        "min_active_rowversion",
        "obj_description",
        "object_id",
        "object_name",
        "object_schema_name",
        "objectproperty",
        "objectpropertyex",
        "original_db_name",
        "original_login",
        "permissions",
        "ps_current_thread_id",
        "ps_thread_id",
        "role_is_member_of",
        "roles_graphml",
        "row_count",
        "row_security_active",
        "schema",
        "schema_id",
        "schema_name",
        "scope_identity",
        "serverproperty",
        "session_context",
        "session_id",
        "session_user",
        "shobj_description",
        "slice_num",
        "stats_date",
        "system_user",
        "type_id",
        "type_name",
        "typeproperty",
        "user",
        "user_id",
        "user_is_member_of",
        "user_name",
        "version",
        "xact_state",
        # Sleep, or burn time on purpose.
        "benchmark",
        "pg_sleep",
        "pg_sleep_for",
        "pg_sleep_until",
        "sleep",
    }
)

# Whole families, by the start of the name. ``pg_`` is every PostgreSQL and
# Redshift system function (files, signals, replication, statistics, settings,
# ``pg_sleep*``): none is needed to answer a data question, and each release
# adds more. ``dblink`` and ``lo_`` are the remote-query and large-object
# families; ``xp_`` SQL Server's extended procedures; ``system$`` Snowflake's
# system functions; ``has_`` (privilege inquiry), ``to_reg`` (does this object
# exist), ``txid_`` and ``suser_`` report on the catalog and the session. The
# rest are MySQL's loadable functions that read keys or logs, or change the
# server (the manual's loadable function reference).
_ALWAYS_BLOCKED_PREFIXES = (
    "asynchronous_connection_failover_",
    "audit_api_",
    "audit_log_",
    "dblink",
    "firewall_group_",
    "group_replication_",
    "has_",
    "keyring_",
    "lo_",
    "masking_dictionar",
    "mysql_firewall_",
    "pg_",
    "read_firewall_",
    "service_get_",
    "service_release_",
    "set_firewall_",
    "suser_",
    "system$",
    "to_reg",
    "txid_",
    "version_tokens_",
    "xp_",
)

# Schemas whose functions leave the database or run what they are handed
# (``aws_s3.query_export_to_s3``, ``aws_lambda.invoke``, ``cron.schedule``,
# ``net.http_get``, ``utl_file.fopen``): a call qualified by one is refused
# whatever its own name is.
_BLOCKED_FUNCTION_SCHEMAS = frozenset(
    {
        "aws_bedrock",
        "aws_comprehend",
        "aws_lambda",
        "aws_ml",
        "aws_s3",
        "cron",
        "dbms_pipe",
        "dbms_sql",
        "net",
        "pgtle",
        "rds_tools",
        "utl_file",
        "utl_http",
        "utl_smtp",
        "utl_tcp",
    }
)

_POSTGRES_BLOCKED_FUNCTIONS = frozenset(
    {
        "brin_desummarize_range",
        "brin_summarize_new_values",
        "brin_summarize_range",
        "change_query_priority",
        "change_session_priority",
        "change_user_priority",
        "current_aws_account",
        "current_session_arn",
        "default_iam_role",
        "get_mounted_role",
        "gin_clean_pending_list",
        "nextval",
        "pg_advisory_lock",
        "pg_advisory_lock_shared",
        "pg_advisory_unlock",
        "pg_advisory_unlock_all",
        "pg_advisory_unlock_shared",
        "pg_advisory_xact_lock",
        "pg_advisory_xact_lock_shared",
        "pg_backup_start",
        "pg_backup_stop",
        "pg_cancel_backend",
        "pg_create_restore_point",
        "pg_log_backend_memory_contexts",
        "pg_logical_emit_message",
        "pg_notify",
        "pg_reload_conf",
        "pg_replication_origin_advance",
        "pg_replication_origin_session_reset",
        "pg_replication_origin_session_setup",
        "pg_replication_origin_xact_setup",
        "pg_rotate_logfile",
        "pg_switch_wal",
        "pg_terminate_backend",
        "pg_try_advisory_lock",
        "pg_try_advisory_lock_shared",
        "pg_try_advisory_xact_lock",
        "pg_try_advisory_xact_lock_shared",
        "pg_wal_replay_pause",
        "pg_wal_replay_resume",
        "reboot_cluster",
        "set_config",
        "setseed",
        "setval",
    }
)

_MYSQL_BLOCKED_FUNCTIONS = frozenset(
    {
        "benchmark",
        "get_lock",
        "is_free_lock",
        "is_used_lock",
        "last_insert_id",
        "load_file",
        "master_pos_wait",
        "release_all_locks",
        "release_lock",
        "sleep",
        "source_pos_wait",
        "sys_eval",
        "sys_exec",
        "wait_for_executed_gtid_set",
        "wait_until_sql_thread_after_gtids",
    }
)

_SNOWFLAKE_BLOCKED_FUNCTIONS = frozenset(
    {
        "system$abort_session",
        "system$cancel_query",
        "system$send_email",
        "system$send_snowflake_notification",
        "system$set_return_value",
        "system$wait",
    }
)

_TSQL_BLOCKED_FUNCTIONS = frozenset(
    {
        "certencoded",
        "certprivatekey",
        "loginproperty",
        "object_definition",
        "opendatasource",
        "openquery",
        "openrowset",
        "pwdcompare",
        "xp_cmdshell",
    }
)

_DIALECT_ALIASES = {
    "postgresql": "postgres",
    "ansi_sql": "postgres",
    "mariadb": "mysql",
    "mssql": "tsql",
    "sqlserver": "tsql",
}

_DIALECT_BLOCKED_FUNCTIONS = {
    "postgres": _POSTGRES_BLOCKED_FUNCTIONS,
    "redshift": _POSTGRES_BLOCKED_FUNCTIONS,
    "mysql": _MYSQL_BLOCKED_FUNCTIONS,
    "snowflake": _SNOWFLAKE_BLOCKED_FUNCTIONS,
    "tsql": _TSQL_BLOCKED_FUNCTIONS,
}

_ALL_KNOWN_BLOCKED_FUNCTIONS = frozenset().union(
    _ALWAYS_BLOCKED_FUNCTIONS,
    _POSTGRES_BLOCKED_FUNCTIONS,
    _MYSQL_BLOCKED_FUNCTIONS,
    _SNOWFLAKE_BLOCKED_FUNCTIONS,
    _TSQL_BLOCKED_FUNCTIONS,
)

# sqlglot node names that are read-shaped but still mutate database/session
# state, or read the server's variables (MySQL ``@@datadir``). Names rather than
# classes keep coa-common independent of sqlglot.
DANGEROUS_SQL_AST_NODE_NAMES = frozenset({"Lock", "NextValueFor", "SessionParameter"})

# Relations that are not tables of a data domain. PostgreSQL and Redshift put
# their catalogs and statistics views (``pg_stats`` holds sample values of every
# column the account can read, ``pg_settings`` the configuration) on the search
# path of every session, so a bare name reaches them; Redshift adds its
# ``STL_`` / ``STV_`` / ``SVL_`` / ``SVV_`` / ``SVCS_`` tables. The schemas are
# the engines' own; ``$`` marks a Trino / Athena metadata table
# (``"orders$files"`` lists per-column minima and maxima).
_SYSTEM_RELATION_PREFIXES = ("pg_", "stl_", "stv_", "svl_", "svv_", "svcs_")
_SYSTEM_SCHEMAS = frozenset(
    {"information_schema", "mysql", "performance_schema", "pg_catalog", "pg_toast", "sys", "system"}
)
_SEARCH_PATH_DIALECTS = frozenset({"postgres", "redshift"})

# sqlglot function types that report on the session or the server
# (``CURRENT_USER``, ``version()``, T-SQL ``OBJECT_ID``): refused for every
# caller like the names above. The clock types (``CurrentDate``,
# ``CurrentTimestamp``, ``CurrentTimezone``) are not among them.
_SESSION_REPORT_NODE_NAMES = frozenset(
    {
        "CurrentAccount",
        "CurrentAccountName",
        "CurrentAvailableRoles",
        "CurrentCatalog",
        "CurrentClient",
        "CurrentDatabase",
        "CurrentIpAddress",
        "CurrentOrganizationName",
        "CurrentOrganizationUser",
        "CurrentRegion",
        "CurrentRole",
        "CurrentRoleType",
        "CurrentSchema",
        "CurrentSchemas",
        "CurrentSecondaryRoles",
        "CurrentSession",
        "CurrentStatement",
        "CurrentTransaction",
        "CurrentUser",
        "CurrentUserId",
        "CurrentVersion",
        "CurrentWarehouse",
        "ObjectId",
        "SessionUser",
    }
)

# Session keywords an engine runs as a function when they are written without
# parentheses and without quotes. The parser reads such a word as a column, and
# in a Trino / Athena table ``user`` can be one; so they are judged per engine,
# on the text written for it, where an unquoted ``user`` is the keyword and a
# column of that name has to be quoted.
_SESSION_KEYWORDS = {
    "postgres": frozenset(
        {"current_catalog", "current_role", "current_schema", "current_user", "session_user", "system_user", "user"}
    ),
    "redshift": frozenset(
        {"current_catalog", "current_role", "current_schema", "current_user", "session_user", "system_user", "user"}
    ),
    "tsql": frozenset({"current_user", "session_user", "system_user", "user"}),
    "mysql": frozenset({"current_user"}),
    "trino": frozenset({"current_catalog", "current_path", "current_schema", "current_user"}),
}

# PostgreSQL built-ins that hand back a whole row when they are given one.
# ``c.to_json`` is ``to_json(c)`` there (a function of one row argument may be
# written as a field), so as a column name each of them reads every column of
# the table. The list is every ``pg_proc`` entry of PostgreSQL 15, 16 and 17
# with one argument (or VARIADIC) of type record, anyelement, "any",
# anynonarray or anycompatible that returned row content when run as
# ``SELECT c.<name> FROM <table> c``, plus ``hstore`` (an extension). It is the
# second line: a user-defined function of a row is not on it. The first line is
# the direct executor's check of the name against the table's real columns
# (``clients/db_adapters/postgres.py``).
ROW_FUNCTION_COLUMN_NAMES = frozenset(
    {
        "any_value",
        "array_agg",
        "concat",
        "hash_record",
        "hstore",
        "json_agg",
        "json_agg_strict",
        "json_build_array",
        "jsonb_agg",
        "jsonb_agg_strict",
        "jsonb_build_array",
        "quote_literal",
        "quote_nullable",
        "record_out",
        "record_send",
        "row_to_json",
        "to_json",
        "to_jsonb",
    }
)

_DANGEROUS_TSQL_TABLE_HINTS = frozenset(
    {
        "holdlock",
        "paglock",
        "readcommittedlock",
        "repeatableread",
        "rowlock",
        "serializable",
        "tablock",
        "tablockx",
        "updlock",
        "xlock",
    }
)


def _normalize_dialect(dialect: Any) -> str:
    value = getattr(dialect, "value", dialect)
    normalized = str(value or "").strip().lower()
    return _DIALECT_ALIASES.get(normalized, normalized)


def _last_sql_word_before(sql: str, end: int) -> str:
    """Return the last non-comment, non-quoted SQL word before ``end``."""
    last_word = ""
    i = 0
    while i < end:
        if sql.startswith("--", i):
            newline = sql.find("\n", i + 2, end)
            i = end if newline < 0 else newline + 1
            continue
        if sql.startswith("/*", i):
            # T-SQL permits nested block comments. Stopping at the first
            # closing delimiter can expose words from the outer comment as
            # executable tokens (for example a fake ``AS`` before a legacy
            # table hint).
            depth = 1
            i += 2
            while i < end and depth:
                if sql.startswith("/*", i):
                    depth += 1
                    i += 2
                elif sql.startswith("*/", i):
                    depth -= 1
                    i += 2
                else:
                    i += 1
            continue

        char = sql[i]
        if char in {"'", '"', "`", "["}:
            closing = "]" if char == "[" else char
            i += 1
            while i < end:
                if sql[i] == closing:
                    # ``]]`` escapes a closing bracket in a T-SQL delimited
                    # identifier, just as doubled quotes escape quote-delimited
                    # identifiers and strings.
                    if i + 1 < end and sql[i + 1] == closing:
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue

        if char.isalnum() or char in {"_", "$", "#", "@"}:
            start = i
            i += 1
            while i < end and (sql[i].isalnum() or sql[i] in {"_", "$", "#", "@"}):
                i += 1
            last_word = sql[start:i]
            continue

        i += 1

    return last_word.lower()


def is_trino_dialect(dialect: Any) -> bool:
    """Return whether a string or generated enum denotes the TRINO dialect."""
    return _normalize_dialect(dialect) == "trino"


def select_tier1_sql_expression(dialects: Sequence[Mapping[str, Any]]) -> str:
    """Select the expression Tier 1 will execute.

    Tier 1 consumes Trino SQL. It prefers an explicitly labelled TRINO entry
    and falls back to the first entry when one is absent.
    Onboarding uses this same helper so it validates the exact expression and
    ordering the resolver will later execute.
    """
    if not dialects:
        return ""
    for entry in dialects:
        if is_trino_dialect(entry.get("dialect", "")):
            return str(entry.get("expression") or "")
    return str(dialects[0].get("expression") or "")


@cache
def dangerous_sql_functions(dialect: str | None) -> frozenset[str]:
    """Return side-effecting function names blocked for ``dialect``.

    Known dialects get their family-specific list plus the universal baseline.
    Unknown or externally preserved OSI dialects get the union of every known
    dangerous function. That conservative fallback is intentional: accepting a
    dialect without a security profile must not weaken the write/serve gate.
    """
    normalized = _normalize_dialect(dialect)
    specific = _DIALECT_BLOCKED_FUNCTIONS.get(normalized)
    if specific is None:
        return _ALL_KNOWN_BLOCKED_FUNCTIONS
    return _ALWAYS_BLOCKED_FUNCTIONS | specific


# sqlglot nodes that carry the name the call was written with. Every other
# function node has a type of its own (``Upper``, ``DateTrunc``), and its
# ``name`` is its first argument, not the function.
_NAMED_CALL_NODE_NAMES = frozenset(
    {"Anonymous", "AnonymousAggFunc", "CombinedAggFunc", "CombinedParameterizedAgg", "ParameterizedAgg"}
)

# A name the checks can read: letters, digits, ``_`` and ``$``. Anything else is
# a quoted spelling such as PostgreSQL's ``U&"pg\005fread_file"``, which the
# database reads as another name than the one written here.
_READABLE_FUNCTION_NAME = re.compile(r"[^\W\d][\w$]*")

UNREADABLE_FUNCTION_NAME = "a function name that is not a plain identifier"


def is_readable_function_name(name: str) -> bool:
    """Whether ``name`` is spelled so that the checks and the database read the same name."""
    return _READABLE_FUNCTION_NAME.fullmatch(name) is not None


def sql_function_name(node: Any) -> str | None:
    """The name a call is written with, folded for comparison; None for a call with a sqlglot type of its own.

    ``QUERY_TO_XML(...)``, ``"query_to_xml"(...)`` and ``pg_catalog.query_to_xml(...)``
    all give ``query_to_xml``: quoting, case and a schema qualifier do not change
    which function the database runs.
    """
    if type(node).__name__ not in _NAMED_CALL_NODE_NAMES:
        return None
    return fold_function_name(str(getattr(node, "name", "") or ""))


def fold_function_name(name: str) -> str:
    """``name`` as the engine will receive it, lower-cased.

    sqlglot writes an unqualified function name in upper case, and upper-casing
    is not ASCII-only: the dotless ``ı`` becomes ``I``, the long ``ſ`` becomes
    ``S``. So ``current_settıng`` is sent as ``CURRENT_SETTING``. The name is
    folded the same way before any comparison (after NFKC, which folds full-width
    letters), so the name that is judged is the name that is sent.
    """
    return unicodedata.normalize("NFKC", name).upper().lower()


def sql_function_qualifiers(node: Any) -> tuple[str, ...]:
    """The schema names a call is qualified with (``aws_s3`` in ``aws_s3.query_export_to_s3(...)``), lower-cased."""
    parent = getattr(node, "parent", None)
    if type(parent).__name__ != "Dot" or getattr(parent, "args", {}).get("expression") is not node:
        return ()
    qualifiers: list[str] = []
    pending: list[Any] = [getattr(parent, "args", {}).get("this")]
    while pending:
        part = pending.pop()
        if type(part).__name__ == "Dot":
            part_args = getattr(part, "args", {})
            pending.extend([part_args.get("expression"), part_args.get("this")])
        else:
            qualifiers.append(str(getattr(part, "name", "") or "").lower())
    return tuple(qualifiers)


def blocked_function_reason(node: Any, dialect: Any = None) -> str | None:
    """Why the function call ``node`` may not run for any caller, or None.

    The one judgment for the firewall, the router's check of the text it wrote
    for an engine, each executor's own check, and metric onboarding: a name on
    the block list of ``dialect`` (:func:`dangerous_sql_functions`), a name of a
    blocked family, a call qualified by a blocked schema, or a name written so
    that it cannot be read. ``node`` is any sqlglot function node.
    """
    blocked = dangerous_sql_functions(_normalize_dialect(dialect))
    name = sql_function_name(node)
    if name is None:
        # A typed node: the names sqlglot knows it by (``CURRENT_USER``). None is
        # on the list today; one that a later sqlglot gives a type stays refused.
        sql_names = getattr(node, "sql_names", None)
        known = {str(n).lower() for n in sql_names()} if callable(sql_names) else set()
        hit = sorted(n for n in known if n in blocked or n.startswith(_ALWAYS_BLOCKED_PREFIXES))
        if hit:
            return hit[0]
        if type(node).__name__ in _SESSION_REPORT_NODE_NAMES:
            return min(known) if known else type(node).__name__
        return None
    if not is_readable_function_name(name):
        return UNREADABLE_FUNCTION_NAME
    if name in blocked or name.startswith(_ALWAYS_BLOCKED_PREFIXES):
        return name
    schemas = sorted(set(sql_function_qualifiers(node)) & _BLOCKED_FUNCTION_SCHEMAS)
    if schemas:
        return f"{schemas[0]}.{name}"
    return None


def system_relation_name(name: Any, *qualifiers: Any) -> str | None:
    """``name`` as written when it is a system catalog or a metadata table by its spelling, else None.

    For a grant that restricts tables or columns, where the engine is not yet
    known: a name of a system family, a name in a system schema, or a ``$``
    metadata table. Such a relation holds other tables' contents or
    descriptions, which no table or column entry of the grant covers.
    """
    bare = str(name or "").lower()
    schemas = [str(q or "").lower() for q in qualifiers if q]
    if "$" in bare or bare.startswith(_SYSTEM_RELATION_PREFIXES) or any(q in _SYSTEM_SCHEMAS for q in schemas):
        return ".".join([*schemas, bare])
    return None


def _search_path_catalog(node: Any, dialect: Any) -> str | None:
    """A PostgreSQL / Redshift catalog relation reached by a bare name (or through ``pg_catalog``)."""
    if type(node).__name__ != "Table" or _normalize_dialect(dialect) not in _SEARCH_PATH_DIALECTS:
        return None
    name = str(getattr(node, "name", "") or "").lower()
    schema = str(getattr(node, "db", "") or "").lower()
    if name.startswith(_SYSTEM_RELATION_PREFIXES) and schema in {"", "pg_catalog"}:
        return name
    return None


def _session_keyword(node: Any, dialect: Any) -> str | None:
    """An unquoted, unqualified ``user`` / ``session_user`` / ... that ``dialect``'s engine runs as a function."""
    if type(node).__name__ != "Column":
        return None
    keywords = _SESSION_KEYWORDS.get(_normalize_dialect(dialect))
    args = getattr(node, "args", {})
    identifier = args.get("this")
    if (
        not keywords
        or type(identifier).__name__ != "Identifier"
        or bool(getattr(identifier, "args", {}).get("quoted"))
        or any(args.get(part) is not None for part in ("table", "db", "catalog"))
    ):
        return None
    name = str(getattr(identifier, "name", "") or "").lower()
    return name if name in keywords else None


def dangerous_sql_ast_reason(node: Any, dialect: Any = None, sql: str = "") -> str | None:
    """Describe a dangerous sqlglot node without importing sqlglot here."""
    node_name = type(node).__name__
    if node_name in DANGEROUS_SQL_AST_NODE_NAMES:
        return node_name

    # ``@@version`` read as Trino or T-SQL is a parameter of a parameter (MySQL
    # reads it as the ``SessionParameter`` above).
    if node_name == "Parameter" and type(getattr(node, "args", {}).get("this")).__name__ == "Parameter":
        return "SystemVariable"

    catalog = _search_path_catalog(node, dialect)
    if catalog is not None:
        return f"SystemCatalog({catalog})"

    keyword = _session_keyword(node, dialect)
    if keyword is not None:
        return f"SessionKeyword({keyword})"

    if node_name == "WithTableHint":
        hints = {
            str(getattr(expression, "name", "")).strip().lower()
            for expression in (getattr(node, "expressions", None) or [])
        }
        dangerous = sorted(hints & _DANGEROUS_TSQL_TABLE_HINTS)
        if dangerous:
            return f"WithTableHint({', '.join(dangerous)})"

    # SQL Server's legacy ``FROM table (TABLOCKX)`` syntax is parsed by
    # sqlglot as a table-valued function, not as WithTableHint. The even older
    # no-parentheses form is parsed as an alias. Inspect the Table wrapper so
    # both encodings share the same policy without regex-parsing SQL text.
    if node_name == "Table" and _normalize_dialect(dialect) == "tsql":
        table_args = getattr(node, "args", {})
        table_expression = table_args.get("this")
        legacy_hints: set[str] = set()
        if type(table_expression).__name__ == "Anonymous":
            for expression in getattr(table_expression, "expressions", None) or []:
                expression_name = type(expression).__name__
                expression_args = getattr(expression, "args", {})
                if expression_name == "Column":
                    identifier = expression_args.get("this")
                    if (
                        type(identifier).__name__ != "Identifier"
                        or bool(getattr(identifier, "args", {}).get("quoted"))
                        or any(expression_args.get(part) is not None for part in ("table", "db", "catalog"))
                    ):
                        continue
                elif expression_name != "Var":
                    # A real table-valued function can receive parameters,
                    # literals, calls, and arbitrary expressions. Only the
                    # simple unquoted identifier shape is ambiguous with
                    # SQL Server's legacy ``table (TABLOCKX)`` hint syntax.
                    continue
                legacy_hints.add(str(getattr(expression, "name", "")).strip().lower())
        alias = table_args.get("alias")
        if alias is not None:
            alias_identifier = getattr(alias, "args", {}).get("this")
            alias_meta = getattr(alias_identifier, "meta", {})
            alias_start = alias_meta.get("start")
            explicit_alias = bool(getattr(alias_identifier, "args", {}).get("quoted")) or (
                isinstance(alias_start, int) and _last_sql_word_before(sql, alias_start) == "as"
            )
            if not explicit_alias:
                legacy_hints.add(str(getattr(alias, "name", "")).strip().lower())
        dangerous = sorted(legacy_hints & _DANGEROUS_TSQL_TABLE_HINTS)
        if dangerous:
            return f"LegacyTableHint({', '.join(dangerous)})"

    return table_source_reason(node, dialect)


# Relation sources that only produce rows from their own arguments and read no
# stored table: ``generate_series(1, 10)``, ``UNNEST(ARRAY[...])`` and the
# explode family (Snowflake ``LATERAL FLATTEN`` parses as ``Explode``). A table
# read inside their arguments (a scalar subquery) is still an ordinary Table
# node, so the authorization checks see it.
_ROW_GENERATOR_NODE_NAMES = frozenset(
    {
        "Explode",
        "ExplodeOuter",
        "ExplodingGenerateSeries",
        "GenerateSeries",
        "Posexplode",
        "PosexplodeOuter",
        "Unnest",
    }
)
_ROW_GENERATOR_FUNCTION_NAMES = frozenset({"generate_series", "unnest"})

# Every SQL Server table hint the legacy ``FROM t (HINT)`` form can carry. Only
# this shape is read as a hint rather than as a call to a table-valued function.
_TSQL_TABLE_HINTS = _DANGEROUS_TSQL_TABLE_HINTS | frozenset(
    {
        "forcescan",
        "forceseek",
        "noexpand",
        "nolock",
        "nowait",
        "readcommitted",
        "readpast",
        "readuncommitted",
        "snapshot",
    }
)


def is_row_generator_source(node: Any) -> bool:
    """Whether a relation source only generates rows from its arguments (see ``_ROW_GENERATOR_NODE_NAMES``)."""
    node_name = type(node).__name__
    if node_name in _ROW_GENERATOR_NODE_NAMES:
        return True
    return node_name == "Anonymous" and str(getattr(node, "name", "")).lower() in _ROW_GENERATOR_FUNCTION_NAMES


def _is_tsql_legacy_hint_call(source: Any) -> bool:
    """``orders (NOLOCK)``: SQL Server's legacy hint syntax, which sqlglot parses as a call."""
    if type(source).__name__ != "Anonymous":
        return False
    expressions = list(getattr(source, "expressions", None) or [])
    if not expressions:
        return False
    for expression in expressions:
        expression_name = type(expression).__name__
        expression_args = getattr(expression, "args", {})
        if expression_name == "Column":
            identifier = expression_args.get("this")
            if (
                type(identifier).__name__ != "Identifier"
                or bool(getattr(identifier, "args", {}).get("quoted"))
                or any(expression_args.get(part) is not None for part in ("table", "db", "catalog"))
            ):
                return False
        elif expression_name != "Var":
            return False
        if str(getattr(expression, "name", "")).strip().lower() not in _TSQL_TABLE_HINTS:
            return False
    return True


def _function_label(node: Any) -> str:
    """A readable name for a function used as a relation (``pg.system.query``, ``TABLE``)."""
    node_name = type(node).__name__
    if node_name == "Dot":
        args = getattr(node, "args", {})
        return f"{_function_label(args.get('this'))}.{_function_label(args.get('expression'))}"
    name = getattr(node, "name", "") if node is not None else ""
    if node_name == "Anonymous" and str(name).lower() == "table":
        inner = list(getattr(node, "expressions", None) or [])
        return f"TABLE({_function_label(inner[0])})" if inner else "TABLE"
    if node_name != "Anonymous" and callable(getattr(node, "sql_name", None)):
        # A typed function's ``.name`` is its first argument, often a string literal:
        # label it by its sqlglot type (``JSONTable``), never by an argument.
        return node_name
    return str(name or node_name)


def _is_identifier_chain(node: Any) -> bool:
    """``a.b.c.d``: a dotted name made only of identifiers, not ``a.b.c.query(...)``."""
    node_name = type(node).__name__
    if node_name == "Identifier":
        return True
    args = getattr(node, "args", {})
    return (
        node_name == "Dot" and _is_identifier_chain(args.get("this")) and _is_identifier_chain(args.get("expression"))
    )


def table_source_reason(node: Any, dialect: Any = None) -> str | None:
    """Why ``node`` is a relation the firewall cannot attribute to stored tables, or None.

    A table-valued function hides what it reads. Trino and Athena pass-through
    functions (``TABLE(pg.system.query(query => 'SELECT ...'))``) hand a second
    statement to the source database as a string literal, and ``TABLE(...)``
    arguments (``system.fn(input => TABLE(t))``) do not parse as Table nodes.
    The same holds for ``OPENQUERY``, ``EXTERNAL_QUERY``, ``JSON_TABLE`` and any
    user-defined table function. So every relation source must be a named
    table, a subquery, or a row generator; anything else is refused, in every
    dialect. A name nested too deeply to inspect is refused too.
    """
    try:
        return _table_source_reason(node, dialect)
    except RecursionError:
        return "UnresolvedTableSource(too deeply nested)"


def _table_source_reason(node: Any, dialect: Any) -> str | None:
    """:func:`table_source_reason` without the recursion guard."""
    node_name = type(node).__name__
    args = getattr(node, "args", {})
    if node_name == "Anonymous" and str(getattr(node, "name", "")).lower() == "table":
        return f"TableFunction({_function_label(node)})"
    if node_name == "TableFromRows":
        return f"TableFunction(TABLE({_function_label(args.get('this'))}))"
    if node_name == "Table":
        source = args.get("this")
        source_name = type(source).__name__
        # A schema-qualified generator (``x.generate_series(...)``) may be a user-defined
        # table function, so only the bare built-in name is a row generator.
        qualified = any(getattr(node, part, "") for part in ("catalog", "db"))
        if _is_identifier_chain(source) or (is_row_generator_source(source) and not qualified):
            return None
        if _normalize_dialect(dialect) == "tsql" and _is_tsql_legacy_hint_call(source):
            return None
        # A call (``Anonymous``, a typed sqlglot ``Func``, which alone carries
        # ``sql_name``, or a dotted call ``a.b.c.query(...)``) is a table function;
        # anything else (a placeholder, a parameter, nothing) names no stored table either.
        if source_name in {"Anonymous", "Dot"} or callable(getattr(source, "sql_name", None)):
            qualifiers = [str(getattr(node, part, "") or "") for part in ("catalog", "db")]
            return f"TableFunction({'.'.join([q for q in qualifiers if q] + [_function_label(source)])})"
        return f"UnresolvedTableSource({source_name})"
    if node_name == "Lateral":
        source = args.get("this")
        if type(source).__name__ == "Subquery" or is_row_generator_source(source):
            return None
        return f"TableFunction(LATERAL {_function_label(source)})"
    return None


def executable_select_shape_error(parsed: Any) -> str | None:
    """Return an error for syntactically parsed but non-executable SELECTs.

    Uses sqlglot's public expression attributes through duck typing so the
    common package does not need to depend on sqlglot itself.
    """
    for node in parsed.walk():
        if type(node).__name__ != "Select":
            continue

        expressions = list(getattr(node, "expressions", None) or [])
        if not expressions:
            return "SELECT statement must include at least one projection."

        has_direct_star = False
        for expression in expressions:
            unalias = getattr(expression, "unalias", None)
            projection = unalias() if callable(unalias) else expression
            projection_name = type(projection).__name__
            projection_this = getattr(projection, "args", {}).get("this")
            if projection_name == "Star" or (projection_name == "Column" and type(projection_this).__name__ == "Star"):
                has_direct_star = True
                break

        if has_direct_star and not getattr(node, "args", {}).get("from_"):
            return (
                "SELECT * without a FROM source is not executable. "
                "Add 'FROM <source_table>' or select a scalar expression."
            )

    return None


def contains_mysql_executable_comment(sql: str, dialect: Any) -> bool:
    """Detect MySQL/MariaDB ``/*! ... */`` comments outside string literals."""
    if _normalize_dialect(dialect) != "mysql":
        return False

    quote = ""
    i = 0
    while i < len(sql):
        char = sql[i]
        if quote:
            # MySQL string literals accept backslash escapes, but backtick-
            # quoted identifiers escape an embedded backtick by doubling it.
            # Treating ``\``` as an escape would skip the identifier's real
            # closing delimiter and hide a following executable comment.
            if char == "\\" and quote != "`":
                i += 2
                continue
            if char == quote:
                if i + 1 < len(sql) and sql[i + 1] == quote:
                    i += 2
                    continue
                quote = ""
            i += 1
            continue

        if char in {"'", '"', "`"}:
            quote = char
            i += 1
            continue
        if sql.startswith("/*!", i):
            return True
        i += 1

    return False
