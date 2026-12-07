# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""SQL Firewall — safety and authorization gate for SQL execution.

Validates and authorizes SQL statements before execution across all engines.
Used by both Tier 1 (pre-compiled metric SQL) and Tier 2 (VKG-generated SQL).

Safety checks (always enforced):
- Only SELECT statements allowed (DDL/DML rejected via sqlglot AST).
- Dangerous functions blocked for every caller: those that run a query, or read a
  table, a file or a connection, given as text (``query_to_xml``, ``dblink``,
  ``pg_read_file``), and those that sleep or change server state. One judgment,
  ``coa_common.sql_safety.blocked_function_reason``, shared with the executors.
- Table functions blocked: every relation must be a named table, a subquery or
  a row generator (``generate_series``, ``UNNEST``). A pass-through query such as
  ``TABLE(pg.system.query(query => '...'))`` hands the source database a second
  statement no check here can see, so it is refused in every dialect.

Authorization (table/column enforcement from the principal's grant profile):
- Table allowlist: every referenced table must appear in `tableAllowlist`.
- Column denylist: referenced columns are evaluated per table against
  `columnDenylist`; `SELECT *` over a restricted table is rejected since the
  denied columns cannot be proven excluded, and so is a whole-row reference
  (the table name or alias used as a value, e.g. ``SELECT to_json(c) FROM t c``).
  A name the statement reads through something that is not a relation in scope
  (a struct field read ``pii.ssn``, a ``USING`` column) is checked against every
  table of the statement; ``NATURAL JOIN``, ``MATCH_RECOGNIZE`` and ``PIVOT``
  read columns they do not name and are rejected beside a restricted table.
  A ``database.table`` key covers every reference that may read that table
  (``_denylist_key_covers``), and the table's metadata tables (``customers$files``).
- Registered relations: under a table allowlist or a column denylist every relation
  a statement names must be one the data domain scanned and a steward approved
  (``registered_relations``). The grant's entries name relations, and an engine
  holds relations no entry names: a view that returns ``ssn`` as ``tax_code``, a
  table ``"ORDERS"`` beside ``orders``. A registered view is read under a column
  denylist only when the grant has an entry for it.
- What runs is what was judged: the checks read a statement's tree, and an engine
  reads text. Under a restriction the tree may hold only parts on a list of known
  ones (``judged_statement``), and the text an engine is handed is never the
  caller's: each executor writes it once from the judged tree
  (``engine_text.write_for_engine``), it may hold nothing that tree does not,
  and :meth:`SQLFirewall.judge_for_engine` judges the grant on the tree that
  was written, with the row cap, the catalogs and the adapter's changes in it. What the
  parser dropped from the caller's text is then not in what runs, and what it
  misread reaches the engine as the misreading the checks judged.
  ``authorized_sql`` stays the statement as it was judged; nothing rewrites it
  on the way to the executor that writes it for its engine.
- The text and the tree, kept beside it: a statement is still refused when its text
  holds what its tree does not (a ``SELECT`` the parser dropped with an argument
  it had no place for, a denied column's name where the tree keeps no name, the
  unit of ``date_trunc(ssn, d)``, a call the parser reads as output names,
  ``DEFAULT(ssn)``): running another statement than the one written would answer
  another question. A star handed to a function other than ``COUNT`` reads every
  column, and a read of an earlier version of a table (``FOR VERSION AS OF``)
  reads the columns it had then: both are refused beside a denied column.
- Function allowlist: under a table allowlist or a column denylist only a
  function listed in ``coa_common.sql_function_allowlist`` runs. What a function
  reads through a string argument is not in the statement's tree, so a block
  list alone cannot keep such a caller inside the grant.
- Fail-closed: queries that cannot be parsed/analyzed are denied, and so is a
  statement holding the keyword ``TABLE`` (``TABLE customers`` used as a query),
  which names a table the parser does not show. Namespace and action-level
  authorization is enforced upstream (API Gateway authorizer).
- Row-level filtering is not done here.

Uses sqlglot for AST-based validation and table/column extraction.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, NamedTuple

import sqlglot
import structlog
from coa_common.sql_function_allowlist import unlisted_function
from coa_common.sql_safety import (
    ROW_FUNCTION_COLUMN_NAMES,
    blocked_function_reason,
    contains_mysql_executable_comment,
    dangerous_sql_ast_reason,
    executable_select_shape_error,
    system_relation_name,
    table_source_reason,
)
from sqlglot.tokens import TokenType

from ..schema_visibility import request_schema_visibility
from .alias_collision import disambiguate_table_aliases
from .cedar_authorizer import CedarAuthorizer, NullCedarAuthorizer, RealCedarAuthorizer
from .engine_text import more_than_the_tree, writing_options
from .identifier_rules import IdentifierComparison, fold_identifier, is_plain, restricts_data, too_long_to_compare
from .judged_statement import unrecognized_part
from .registered_relations import RegisteredRelation, RegisteredRelations, entry_names_view
from .strategy import is_bare_not_answerable_sql
from .table_qualifier import identifiers_bind_everywhere, read_two_ways, real_tables, resolves_to_cte

logger = structlog.get_logger(__name__)

_COMMENT_PATTERN = re.compile(r"/\*.*?\*/|--[^\n]*", re.DOTALL)

_BLOCKED_STATEMENTS = re.compile(
    r"^\s*(MSCK\s+REPAIR|CREATE|DROP|ALTER|INSERT|DELETE|UPDATE|MERGE|UNLOAD|PREPARE|EXECUTE|EXPLAIN)\b",
    re.IGNORECASE,
)

# Allowlist: only these top-level AST node types pass validation.
# - Select: plain queries and CTE-wrapped queries
# - Union/Intersect/Except: set operations combining SELECT results
# Pattern from Apache Airflow common-ai sql_validation (allowlist > denylist).
_SAFE_STATEMENT_TYPES: tuple[type[sqlglot.exp.Expression], ...] = (
    sqlglot.exp.Select,
    sqlglot.exp.Union,
    sqlglot.exp.Intersect,
    sqlglot.exp.Except,
)

# Deep-scan denylist: data-modifying nodes that must not appear anywhere in
# the AST, even inside otherwise-safe set operations or CTEs. Catches bypass
# vectors like `WITH d AS (DELETE FROM t RETURNING *) SELECT * FROM d`.
_DATA_MODIFYING_NODES: tuple[type[sqlglot.exp.Expression], ...] = (
    sqlglot.exp.Insert,
    sqlglot.exp.Update,
    sqlglot.exp.Delete,
    sqlglot.exp.Merge,
    sqlglot.exp.Into,
    sqlglot.exp.Create,
    sqlglot.exp.Drop,
    sqlglot.exp.Alter,
)


# Leading keywords of a statement that changes data or schema. A subset of what
# ``_BLOCKED_STATEMENTS`` refuses: ``EXPLAIN``, ``PREPARE`` and the like are
# refused too, but they are not a request to change anything.
_WRITE_STATEMENTS = re.compile(r"^\s*(CREATE|DROP|ALTER|INSERT|DELETE|UPDATE|MERGE|TRUNCATE)\b", re.IGNORECASE)


def is_data_changing_statement(sql: str | None) -> bool:
    """True when ``sql`` is, or holds, a statement that would change data or schema.

    Says why a statement is unsafe, for the caller that has to tell the asker
    (``ReadOnlyRequestError``); it allows nothing and is never an authorization
    check. The firewall refuses every such statement whatever this returns.

    A statement that cannot be read is not called a write: the firewall's own
    refusal of it then stands.
    """
    if not sql or not sql.strip():
        return False
    if _WRITE_STATEMENTS.match(_COMMENT_PATTERN.sub(" ", sql)):
        return True
    try:
        statements = sqlglot.parse(sql, read="trino")
    except Exception:
        # A parse error, or the parser failing in a way of its own: not read, so not called a write.
        return False
    return any(
        isinstance(node, (*_DATA_MODIFYING_NODES, sqlglot.exp.TruncateTable))
        for statement in statements
        if statement is not None
        for node in statement.walk()
    )


# Grant profile keys carrying the principal's resolved data-access overrides.
# These mirror the ResourceRoleMapping fields written by the control-plane
# grant API (tableAllowlist: list[str], columnDenylist: dict[str, list[str]]).
_TABLE_ALLOWLIST_KEY = "tableAllowlist"
_COLUMN_DENYLIST_KEY = "columnDenylist"


# Nodes whose presence makes a projection depend on the rows read (a column, a
# star, an aggregate or a window); a projection with none of them is a constant.
_DATA_DEPENDENT_NODES: tuple[type[sqlglot.exp.Expression], ...] = (
    sqlglot.exp.Column,
    sqlglot.exp.Star,
    sqlglot.exp.AggFunc,
    sqlglot.exp.Window,
)


def _references_a_table(parsed: sqlglot.exp.Expression | None) -> bool:
    """Whether ``parsed`` reads at least one real table.

    CTE references and row generators (``generate_series(...)``, ``UNNEST``)
    parse as ``Table`` nodes but read no stored data, so they do not count.
    Other table functions never reach this check: ``table_source_reason``
    refuses them in the safety check first.
    ``None`` (nothing parsed) returns False, so the caller refuses it.

    A reference counts as a CTE here when it binds to one on *any* engine
    (``on_any_engine``), the opposite of the table checks: Trino/Athena bind
    ``FROM x`` to ``WITH X``, so counting it as a stored table would skip this
    refusal for a statement that reads only its own constants.
    """
    if parsed is None:
        return False
    return any(
        table.name and not isinstance(table.this, sqlglot.exp.Func) and not resolves_to_cte(table, on_any_engine=True)
        for table in parsed.find_all(sqlglot.exp.Table)
    )


def _set_operation_branches(parsed: sqlglot.exp.Expression) -> list[sqlglot.exp.Expression]:
    """The SELECT branches of a top-level (possibly nested) UNION/INTERSECT/EXCEPT."""
    if isinstance(parsed, sqlglot.exp.SetOperation):
        return _set_operation_branches(parsed.left) + _set_operation_branches(parsed.right)
    if isinstance(parsed, sqlglot.exp.Subquery):
        return _set_operation_branches(parsed.this)
    return [parsed]


def _is_inert_constant(projection: sqlglot.exp.Expression) -> bool:
    """A bare number, boolean or NULL (optionally aliased): a constant that cannot spell a name."""
    node = projection.this if isinstance(projection, sqlglot.exp.Alias) else projection
    if isinstance(node, sqlglot.exp.Literal):
        return not node.is_string
    return isinstance(node, sqlglot.exp.Boolean | sqlglot.exp.Null)


def _projects_only_constants(parsed: sqlglot.exp.Expression) -> bool:
    """Whether any top-level (UNION) branch projects only constants, at least one text-capable.

    ``SELECT 'customer_id' AS c FROM orders`` reads a table but returns only
    text from the statement itself, so for a schema-blind caller it is the same
    echo channel as a FROM-less SELECT. A projection is data-dependent when it
    contains a column, star, aggregate or window; a constant that is a bare
    number/boolean/NULL (``SELECT 1 FROM t``) cannot carry a name and is not
    counted against the statement, but string literals and constant
    expressions (``CHR(99) || CHR(117)``) are. One such branch is enough: a
    UNION with a data branch still returns the constant branch's text.
    """
    return any(_branch_echoes_text(branch) for branch in _set_operation_branches(parsed))


def _branch_echoes_text(branch: sqlglot.exp.Expression) -> bool:
    if not isinstance(branch, sqlglot.exp.Select) or not branch.expressions:
        return False
    text_constant = False
    for projection in branch.expressions:
        if any(isinstance(node, _DATA_DEPENDENT_NODES) for node in projection.walk()):
            return False
        text_constant = text_constant or not _is_inert_constant(projection)
    return text_constant


def _schema_echo_refusal(parsed: sqlglot.exp.Expression | None) -> tuple[str, StatementRefusal] | None:
    """Why a statement can only echo text from its own SQL, or None when it reads data."""
    if not _references_a_table(parsed):
        return _NO_TABLE_REASON, StatementRefusal.NO_TABLE
    if parsed is not None and _projects_only_constants(parsed):
        return _CONSTANT_PROJECTION_REASON, StatementRefusal.CONSTANT_PROJECTION
    return None


_NO_TABLE_REASON = "Query must read from a data source"
_CONSTANT_PROJECTION_REASON = "Query must return data from a data source"


class StatementRefusal(StrEnum):
    """Why the firewall refused a statement for what it IS, not for what it reads.

    The two refusals of the schema-echo guard say "this statement answers no
    data question" and nothing about the caller's rights: the model wrote a
    statement that reads no stored table, or that returns only text from
    itself. The statement is never run. A caller that sees ``not_a_data_query``
    on a :class:`FirewallResult` leaves that way of answering and lets the next
    one try (README of this package, "When a generated statement is refused").

    The list is closed, and :meth:`SQLFirewall._deny` marks nothing by default:
    a refusal added to the firewall later ends the request with 403 like every
    access denial, unless it is deliberately given a member here. Two refusals
    are deliberately NOT members although they are also about the statement's
    shape: a relation that cannot be attributed to stored tables (which arises
    only under a table or column restriction), and a statement that cannot be
    read for authorization (``TABLE customers`` used as a query; for every
    caller, because the policy is handed the statement's tables too). Both are
    data queries whose tables the firewall cannot name, so it cannot tell that
    they stay inside the grant, and they end the request.

    A member is only ever given to a statement the authorization checks
    allowed: :meth:`SQLFirewall.evaluate` runs them first, so a statement of
    one of these shapes that also names a table or column outside the grant
    (or is asked under a grant that cannot be read, or without a role) is an
    access denial like any other.
    """

    NO_TABLE = "no_table"
    CONSTANT_PROJECTION = "constant_projection"


# The status a trace step takes when a statement is left for one of the reasons
# above, and the fixed text of its detail. Neither carries SQL or a name.
NOT_A_DATA_QUERY_STATUS = "not_a_data_query"


def not_a_data_query_detail(kind: StatementRefusal) -> dict[str, str]:
    """The trace detail of a statement left as not a data query: two fixed codes."""
    return {"skipped": NOT_A_DATA_QUERY_STATUS, "kind": kind.value}


def _normalized_table_allowlist(allowlist_raw: list[Any] | tuple[Any, ...] | None) -> set[str] | None:
    """Lower-cased ``tableAllowlist``, or None when the grant sets no table constraint.

    The one place the allowlist is normalized, shared by :meth:`SQLFirewall.evaluate`
    and :func:`tables_visible_to` so the SQL gate and the trace filter cannot
    disagree about which tables a principal may see.

    SQL identifiers are case-insensitive for unquoted names, so the allowlist must
    not be bypassed by varying case (e.g. ``SELECT * FROM ORDERS``).

    ``is not None``, not truthiness: an ABSENT allowlist means "no table
    constraint", but an explicitly EMPTY one means "no tables permitted".

    Raises:
        TypeError: If a member cannot be converted (callers fail closed).
    """
    if allowlist_raw is None:
        return None
    return {_grant_table_key(t) for t in allowlist_raw}


# The root Glue Data Catalog, lower-cased: Athena's built-in ``AwsDataCatalog``
# and Redshift's Glue auto-mount external catalog. A ``database.table`` grant
# entry names a table in it, so ``awsdatacatalog.crm_db.customers`` is the same
# entry. Shared by the executors' routing and rewrite checks so they cannot drift.
AWS_DATA_CATALOG = "awsdatacatalog"


def _grant_name(entry: Any) -> str:
    """One name of a grant entry (a part of a table entry, a denied column), as references are matched against it.

    Lower-cased, without the blanks and quotes around it: ``"SSN"`` and ``ssn `` are ``ssn``.
    A column can be named with such a character at either end (``items[]``), so a
    denied column is also kept as written (see :meth:`SQLFirewall._authorize`).
    """
    return str(entry).lower().strip().strip('"`[]')


def _grant_table_key(entry: Any) -> str:
    """One ``tableAllowlist`` / ``columnDenylist`` table entry, as references are matched against it.

    Each part read by :func:`_grant_name` (``"Customers"`` is ``customers``), and
    ``awsdatacatalog.database.table`` reads as ``database.table``.
    """
    parts = [_grant_name(part) for part in str(entry).split(".")]
    if len(parts) == 3 and parts[0] == AWS_DATA_CATALOG:
        parts = parts[1:]
    return ".".join(parts)


def _entries_as_written(allowlist_raw: Any) -> set[str]:
    """The ``tableAllowlist`` entries with their case kept: each part without the blanks and quotes around it.

    ``awsdatacatalog.database.table`` reads as ``database.table``, as in `_grant_table_key`.
    """
    entries: set[str] = set()
    for entry in allowlist_raw or ():
        parts = [str(part).strip().strip('"`[]') for part in str(entry).split(".")]
        if len(parts) == 3 and parts[0].lower() == AWS_DATA_CATALOG:
            parts = parts[1:]
        entries.add(".".join(parts))
    return entries


def _denylist_key_covers(key: str, table: str, database: str) -> bool:
    """Whether the ``columnDenylist`` key ``key`` restricts a reference to ``table``.

    ``database`` is the database the reference names, in whatever catalog, or
    ``""``. A bare key restricts every table of its name. A ``database.table``
    key restricts that table and every reference that may read it: one naming no
    database (the executor supplies the namespace's), one naming that database
    in any catalog (a catalog can be registered under a second name), and one
    naming the database's logical schema (``public__1a2b3c4d``, which
    ``restore_source_schemas`` puts back to ``public`` after authorization). A
    reference naming another database is a different table.

    A key is one string, and a quoted name may hold a dot (``"crm.db".customers``).
    So the key is compared whole first, and its table is whatever the reference's
    table matches at its end; the database it names is then all that is written
    before the table, or any trailing part of that (after a catalog). A key whose
    database part is empty (``.customers``) is read as a bare key.
    """
    # Whether a capital sigma lower-cases to a final sigma depends on where a name
    # ends, and a key holding a dotted name is cut differently from the reference.
    key, table, database = (text.replace("ς", "σ") for text in (key, table, database))
    if key == table:
        return True
    if not key.endswith(f".{table}"):
        return False
    qualifier = key[: -len(table) - 1].split(".")
    if not qualifier[-1] or not database:
        return True
    return any(
        database == name or database.startswith(f"{name}__")
        for name in (".".join(qualifier[start:]) for start in range(len(qualifier)))
    )


# What a lake connector answers under ``"<table>$<name>"``: Trino's Iceberg, Hive,
# Delta Lake and Hudi connectors (their table-type enums), and the Iceberg
# metadata tables other engines have. ``$data`` is the table itself.
_METADATA_TABLE_SUFFIXES = frozenset(
    {
        "data",
        "history",
        "metadata_log_entries",
        "snapshots",
        "manifests",
        "all_manifests",
        "partitions",
        "files",
        "entries",
        "all_entries",
        "properties",
        "refs",
        "materialized_view_storage",
        "transactions",
        "timeline",
        "data_files",
        "delete_files",
        "all_files",
        "all_data_files",
        "all_delete_files",
        "position_deletes",
    }
)


def _metadata_table_base(table: str) -> str:
    """The table that ``table`` is a metadata table of (``customers`` for ``customers$files``), else ``""``.

    Read from the end of the name, as Hive does: ``a$b$partitions`` belongs to
    ``a$b``. Any other name with a ``$`` is a table of its own (``orders$2024``).
    """
    base, _, suffix = table.rpartition("$")
    return base if suffix in _METADATA_TABLE_SUFFIXES else ""


def _key_readings(key: str, table: str, database: str) -> tuple[tuple[str, str, str], ...]:
    """A ``columnDenylist`` key and a reference, as they are compared: lower-cased, and folded.

    The folded reading (``identifier_rules.fold_identifier``) is added, never
    substituted: what the lower-cased comparison covered stays covered.
    """
    return (
        (key, table, database),
        (fold_identifier(key), fold_identifier(table), fold_identifier(database)),
    )


def _key_covers(key: str, table: str, database: str) -> bool:
    """`_denylist_key_covers` in either reading of the names."""
    return any(_denylist_key_covers(*reading) for reading in _key_readings(key, table, database))


def _key_covers_base_of(key: str, table: str, database: str) -> str:
    """The table that ``table`` is a metadata table of, when ``key`` restricts that table; else ``""``."""
    for folded_key, name, folded_database in _key_readings(key, table, database):
        base = _metadata_table_base(name)
        if base and _denylist_key_covers(folded_key, base, folded_database):
            return base
    return ""


def _reference_identifiers(parsed: sqlglot.exp.Expression) -> Iterator[tuple[sqlglot.exp.Identifier, bool]]:
    """Every name ``parsed`` refers to, with whether it is part of a stored table's name.

    Every identifier except one the statement itself defines (an output alias, a
    table alias and its column list, a CTE's name): those name nothing in the
    database. A reference to such an alias is yielded like any other name: whether
    it binds to the alias is the engine's comparison too.
    """
    for node in parsed.find_all(sqlglot.exp.Identifier):
        parent = node.parent
        if isinstance(parent, sqlglot.exp.TableAlias) or node.arg_key == "alias":
            continue
        yield node, isinstance(parent, sqlglot.exp.Table)


_COLLATION_REASON = "on a data source that compares names by collation"


def _incomparable_name(
    parsed: sqlglot.exp.Expression,
    comparison: IdentifierComparison,
    *,
    grant_names: list[str],
    restricted_names: list[str],
    reads_restricted_table: bool,
) -> str | None:
    """The denial reason for a name that cannot be compared with the grant's, or None.

    ``grant_names`` are the parts of the ``columnDenylist`` keys, ``restricted_names``
    the denied columns of the keys that cover a table the statement reads.

    On every engine: a name longer than an engine keeps. Where names are compared
    by collation: a table name that is not plain (it may be a restricted table), a
    key that is not plain (any table may be the one it names) and, beside a
    restricted table, a column name or a denied name that is not plain.
    """
    references = list(_reference_identifiers(parsed))
    for node, _ in references:
        if too_long_to_compare(node.this):
            return "Access denied: a name in the query is too long to compare with the restricted columns"
    if comparison is IdentifierComparison.BY_CASE:
        return None
    for name in grant_names:
        if not is_plain(name):
            return f"Access denied: the column restriction names a table that cannot be compared {_COLLATION_REASON}"
    for node, names_a_table in references:
        if (names_a_table or reads_restricted_table) and not is_plain(node.this):
            return f"Access denied: a name in the query cannot be told apart from a restricted one {_COLLATION_REASON}"
    if reads_restricted_table:
        for name in restricted_names:
            if not is_plain(name):
                return (
                    f"Access denied: a restricted column of a table in the query cannot be compared {_COLLATION_REASON}"
                )
    return None


def _qualified_reference(catalog: str, database: str, table: str) -> str:
    """``database.table`` for a reference a database-qualified grant entry can match, else ``""``.

    Only a reference naming its database, in no catalog or in the root Glue
    catalog: ``othercat.crm_db.customers`` is not the table a ``crm_db.customers``
    grant names.
    """
    if not database or (catalog and catalog.lower() != AWS_DATA_CATALOG):
        return ""
    # Each name on its own, as an entry is read: a capital sigma lower-cases
    # differently at the end of a name than before the dot of a joined one.
    return f"{database.lower()}.{table.lower()}"


def _bare_table_name(name: str) -> str:
    """Last identifier component of a table name, unquoted and lower-cased.

    Mirrors how :meth:`SQLFirewall._analyze_refs` keys a referenced table
    (sqlglot's ``Table.name``, lower-cased), so ``db.Orders`` and ``"orders"``
    both match an allowlist entry ``orders`` — exactly the tables the firewall
    would let a query read.
    """
    last = str(name).strip().rsplit(".", 1)[-1]
    return last.strip().strip('"`[]').lower()


def tables_visible_to(tables: list[str] | None, profile: dict[str, Any] | None) -> list[str]:
    """Drop the table names the principal's ``tableAllowlist`` does not permit.

    Use on every table list that reaches the caller (trace step details, response
    metadata). The firewall already stops SQL against a table outside the
    allowlist; this keeps the NAMES of such tables — surfaced by retrieval or the
    FK walk, never queried — out of what the caller sees.

    No allowlist on the grant: the list is returned unchanged (as a new list). A
    malformed allowlist: nothing is returned (fails closed, as the firewall
    denies every query for such a grant).
    """
    names = list(tables or [])
    allowlist_raw = (profile or {}).get(_TABLE_ALLOWLIST_KEY)
    if allowlist_raw is None:
        return names
    if not isinstance(allowlist_raw, (list, tuple)):
        logger.warning("trace_table_filter_malformed_allowlist", reason="expected list")
        return []
    try:
        allowlist = _normalized_table_allowlist(allowlist_raw)
    except TypeError:
        logger.warning("trace_table_filter_malformed_allowlist", reason="non-iterable members")
        return []
    if allowlist is None:
        return names
    # A name that normalizes to nothing ("", ".", "db.") is not a table; never let
    # it match an empty-string allowlist entry.
    return [t for t in names if (bare := _bare_table_name(t)) and _name_allowed(t, bare, allowlist)]


def column_denylist_for(name: str, profile: dict[str, Any] | None) -> frozenset[str] | None:
    """The names the grant's ``columnDenylist`` denies on the table (or graph source) ``name``.

    Entries are matched like ``tableAllowlist`` entries (case-insensitive, by bare name);
    the denied names are returned as written. An empty set means no restriction; ``None``
    means the denylist is malformed (callers fail closed).
    """
    raw = (profile or {}).get(_COLUMN_DENYLIST_KEY)
    if raw is None:
        return frozenset()
    if not isinstance(raw, dict):
        return None
    bare = _bare_table_name(name)
    denied: set[str] = set()
    for table, columns in raw.items():
        if not _name_allowed(str(table), _bare_table_name(str(table)), {bare}):
            continue
        if not isinstance(columns, (list, tuple)):
            return None
        denied.update(str(c) for c in columns)
    return frozenset(denied)


def _name_allowed(name: str, bare: str, allowlist: set[str]) -> bool:
    """A listed table name passes a bare entry for its table, or a ``database.table`` entry naming it."""
    if bare in allowlist:
        return True
    parts = _grant_table_key(name).split(".")
    if len(parts) < 2:
        return False
    catalog = parts[-3] if len(parts) >= 3 else ""
    qualified = _qualified_reference(catalog, parts[-2], parts[-1])
    return bool(qualified) and qualified in allowlist


def _cedar_table_names(tables: list[str]) -> list[str]:
    """The referenced tables in one spelling per table, for the Cedar gate.

    Lower-cased, with the root Glue catalog dropped, as grant entries are read
    (`_grant_table_key`): ``crm_db.customers``, ``"CRM_DB".customers`` and
    ``AwsDataCatalog.crm_db.customers`` all name one table, so a table-scoped
    policy sees ``crm_db.customers`` for each. Order kept, duplicates dropped.
    """
    out: list[str] = []
    for table in tables:
        key = _grant_table_key(table)
        if key and key not in out:
            out.append(key)
    return out


class UnsafeSQLError(ValueError):
    """Raised when SQL fails safety validation (non-SELECT, dangerous functions, etc.)."""

    #: The blocked function, when that is why the statement is unsafe; else "".
    blocked_function: str = ""


class NamespaceSQLScopeError(ValueError):
    """Raised when SQL names an object outside the requested namespace's sources."""


def _relation_sources(select: sqlglot.exp.Select) -> list[sqlglot.exp.Expression]:
    """The FROM and JOIN items of one SELECT (its own scope, not nested queries)."""
    # sqlglot renamed "from" to "from_"; read both under the >=25 floor.
    from_ = select.args.get("from_") or select.args.get("from")
    sources = [from_.this] if from_ is not None else []
    return sources + [join.this for join in select.args.get("joins") or []]


def _identifier(node: sqlglot.exp.Expression) -> sqlglot.exp.Identifier:
    """A column's name or qualifier as an Identifier, quoting kept."""
    return node if isinstance(node, sqlglot.exp.Identifier) else sqlglot.exp.to_identifier(node.name)


_UNREADABLE_REASON = "Query could not be parsed for authorization"
_NOT_AS_WRITTEN_REASON = (
    "Access denied: under a table or column restriction the text handed to an engine has to be "
    "what is written from the judged statement and nothing more, and this one is not"
)


def _holds_table_keyword(sql: str, dialect: str) -> bool:
    """Whether ``sql`` holds the keyword ``TABLE`` outside a quoted name, a string or a comment.

    ``TABLE customers`` is a query: the engine reads the stored table
    ``customers``, as ``SELECT * FROM customers`` does, wherever a query may
    stand (a FROM item, a CTE body, an ``IN`` / ``EXISTS`` / scalar subquery).
    sqlglot has no such node. It reads a table or a column *called* ``TABLE``
    with the alias ``customers``, so no reference check sees the table. Which
    misreading it picks depends on the position, so the keyword is looked for in
    the tokens instead of in the tree: unquoted ``TABLE`` is reserved on every
    engine and names nothing in a statement that passed the safety check (the
    table-function form ``TABLE(...)`` is refused there). ``sql`` has been parsed
    in ``dialect`` by then, so it tokenizes.
    """
    return any(token.token_type == TokenType.TABLE for token in sqlglot.tokenize(sql, read=dialect))


# Token kinds that hold a constant, never a name: a denied name inside one reads no column.
_CONSTANT_TOKENS = frozenset(
    token_type
    for name in (
        "STRING",
        "NATIONAL_STRING",
        "RAW_STRING",
        "UNICODE_STRING",
        "HEX_STRING",
        "BIT_STRING",
        "BYTE_STRING",
        "HEREDOC_STRING",
        "NUMBER",
    )
    if (token_type := getattr(TokenType, name, None)) is not None
)


# Words Athena and Trino reserve (the engines' keyword lists; only those both list,
# all reserved since SQL-92): unquoted, none of them is ever a column there, so a
# denied column called ``group`` or ``end`` does not close ``GROUP BY`` or ``CASE``.
# A word only a later Trino reserves is left out: Athena may still read it as a name.
# fmt: off
_NEVER_AN_UNQUOTED_NAME = frozenset({
    "alter", "and", "as", "between", "by", "case", "cast", "constraint", "create", "cross", "current_date",
    "current_time", "current_timestamp", "deallocate", "delete", "describe", "distinct", "drop", "else", "end",
    "escape", "except", "exists", "extract", "false", "for", "from", "full", "group", "having", "in", "inner",
    "insert", "intersect", "into", "is", "join", "left", "like", "natural", "not", "null", "on", "or", "order",
    "outer", "prepare", "right", "select", "table", "then", "true", "union", "using", "values", "when", "where",
    "with",
})
# fmt: on


def _unread_query(sql: str, parsed: sqlglot.exp.Expression, dialect: str) -> bool:
    """Whether ``sql`` holds a ``SELECT`` that the tree read from it does not.

    Athena is handed the text, and every check here reads the tree. The parser
    drops what it has no place for: the arguments past the ones it knows of a
    function it has a type for (``FLOOR(a, 1, (SELECT ssn FROM customers_v))``
    reads as ``FLOOR(a, 1)``). A query dropped that way names tables and columns
    no check sees, and the engine would still be handed them. Unquoted ``SELECT``
    is reserved on every engine and starts a query wherever it stands, so the
    two counts differ exactly when a query was lost.
    """
    written = sum(1 for token in sqlglot.tokenize(sql, read=dialect) if token.token_type == TokenType.SELECT)
    return written != sum(1 for _ in parsed.find_all(sqlglot.exp.Select))


def _restricted_name_outside_the_tree(
    sql: str, parsed: sqlglot.exp.Expression, dialect: str, denied: set[str]
) -> str | None:
    """A denied column's name that ``sql`` holds as a word and the tree read from it does not hold as a name.

    The column checks read the names of the tree. The parser does not keep every
    word of the text as a name: the unit of ``date_trunc(ssn, d)`` becomes a
    keyword of the tree (as ``'day'`` does), an argument it has no place for is
    dropped. Athena is handed the text, where ``ssn`` is a column: the unit is an
    ordinary argument there, and a value that is no unit comes back in the
    engine's error (``'078-05-1120' is not a valid DATE field``).

    So every word of the text that is a denied name (lower-cased or folded, as the
    column checks compare) must be a name in the tree, where those checks judged
    it or found it to be an alias. Counted per name; a word that calls a function
    (``year(d)``), the text of a constant and a word the engines reserve
    (`_NEVER_AN_UNQUOTED_NAME`) are no names. A denied column called like any other
    word of the statement's own syntax (``date``, ``year``, ``desc``) is refused
    beside ``CAST(x AS date)``, ``INTERVAL '1' YEAR`` or ``ORDER BY x DESC`` as
    well: Trino reads such a word as a column wherever a name may stand, and the
    two cannot be told apart here.
    """
    denied_folded = {fold_identifier(name) for name in denied}

    def restricted(word: Any) -> str | None:
        folded = fold_identifier(word) if isinstance(word, str) else ""
        return folded if folded in denied_folded else None

    tokens = sqlglot.tokenize(sql, read=dialect)
    written: dict[str, int] = {}
    for position, token in enumerate(tokens):
        if token.token_type in _CONSTANT_TOKENS:
            continue
        if token.token_type != TokenType.IDENTIFIER and token.text.lower() in _NEVER_AN_UNQUOTED_NAME:
            continue
        calls = position + 1 < len(tokens) and tokens[position + 1].token_type == TokenType.L_PAREN
        name = None if calls else restricted(token.text)
        if name is not None:
            written[name] = written.get(name, 0) + 1
    if not written:
        return None
    held: dict[str, int] = {}
    for node in parsed.find_all(sqlglot.exp.Identifier):
        name = restricted(node.this)
        if name is not None:
            held[name] = held.get(name, 0) + 1
    return next((name for name in sorted(written) if written[name] > held.get(name, 0)), None)


def _parenthesized_tables(source: sqlglot.exp.Expression) -> set[str] | None:
    """Stored tables a parenthesized table reference reads, or None when it is not one.

    ``FROM (customers) c`` and ``FROM ((customers JOIN orders ON ...)) c`` parse as
    a Subquery wrapping a Table: the alias names those stored tables, not a row
    built by a SELECT. A wrapped CTE reference reads only what the CTE projected.
    """
    body = source
    while isinstance(body, (sqlglot.exp.Subquery, sqlglot.exp.Paren)):
        body = body.this
    if body is source or isinstance(body, sqlglot.exp.Query):
        return None
    return {t.name.lower() for t in real_tables(body)}


def _relation_names(source: sqlglot.exp.Expression) -> list[sqlglot.exp.Identifier]:
    """The names a FROM/JOIN item declares, quoting kept: its alias first, then a stored table's own name."""
    names = []
    alias = source.args.get("alias")
    if isinstance(alias, sqlglot.exp.TableAlias) and isinstance(alias.this, sqlglot.exp.Identifier):
        names.append(alias.this)
    if isinstance(source, sqlglot.exp.Table) and isinstance(source.this, sqlglot.exp.Identifier):
        names.append(source.this)
    return names


def _source_tables(source: sqlglot.exp.Expression) -> set[str]:
    """Stored tables a FROM/JOIN item reads directly; none for a CTE or derived query."""
    if isinstance(source, sqlglot.exp.Table):
        return set() if resolves_to_cte(source) else {source.name.lower()}
    return _parenthesized_tables(source) or set()


# Words an engine reads as a column of the table although no column is called so: SQL Server's names for
# the identity column and the row-GUID column, MySQL's (and MariaDB's) for an integer primary key.
_COLUMNS_BY_ANOTHER_NAME = frozenset({"identitycol", "rowguidcol", "_rowid"})


def _added_by_the_engine(name: str) -> bool:
    """Whether ``name`` (lower-cased) is a column an engine adds to a table, not one of the table's own.

    ``$path``, ``$partition``, ``$bucket``, ``$file_modified_time`` (Trino's Hive,
    Iceberg and Delta connectors; Athena), ``$identity`` and ``$rowguid`` (SQL
    Server's names for the identity and the row-GUID column), and the bare words
    that stand for a column of the table: ``IDENTITYCOL`` and ``ROWGUIDCOL`` (SQL
    Server, in any case), ``_rowid`` (MySQL and MariaDB: the integer primary
    key). No table column starts with ``$`` on an engine served here unless it is
    quoted, and then the engine's own reading of the name wins, so every such
    name is treated as the engine's.
    """
    return name.startswith("$") or name in _COLUMNS_BY_ANOTHER_NAME


def _counts_rows(parent: sqlglot.exp.Expression | None) -> bool:
    """Whether a ``*`` under ``parent`` reads no column of its own: ``COUNT(*)`` (``COUNT_BIG(*)``), ``c.*``, ``(c).*``.

    The star of ``c.*`` is a Column, charged to its table where columns are; ``(c).*``
    spreads the value before it, which the tree holds and the checks judge.
    """
    if isinstance(parent, sqlglot.exp.Count | sqlglot.exp.Column | sqlglot.exp.Dot):
        return True
    return isinstance(parent, sqlglot.exp.Anonymous) and str(parent.this).lower() == "count_big"


def _unnamed_column_read(parsed: sqlglot.exp.Expression, joins: list[sqlglot.exp.Join]) -> str | None:
    """The construct in ``parsed`` that reads columns it does not name, worded for the denial; None without one."""
    if any(str(join.args.get("method") or "").upper() == "NATURAL" for join in joins):
        return "NATURAL JOIN may read"
    if parsed.find(sqlglot.exp.MatchRecognize) is not None:
        return "MATCH_RECOGNIZE may expose"
    if parsed.find(sqlglot.exp.Pivot) is not None:
        return "PIVOT may expose"
    return None


class _TableRef(NamedTuple):
    """One distinct reference to a stored table, as grant entries are matched against it."""

    # The table's bare name, lower-cased.
    table: str
    # The database the reference names, lower-cased, whatever its catalog; "" when it names none.
    database: str
    # ``database.table`` for a ``database.table`` allowlist entry to match, or "" (see `_qualified_reference`).
    qualified: str


class _Binding(NamedTuple):
    """What a relation name binds to in the scopes enclosing a reference (see ``_bind_relation``)."""

    tables: set[str]
    on_every_engine: bool


def _has_column(source: sqlglot.exp.Expression, column: str) -> bool:
    """Whether the FROM/JOIN item ``source`` is known to have a column ``column`` (lower-cased).

    Known for a name in the item's alias column list, and for a name a derived
    table projects under an explicit alias or as a plain column: the names every
    engine gives those. Any other projection (a literal, a cast, a call) is named
    by the engine, not by the statement. A stored table's columns are not known
    here.
    """
    alias = source.args.get("alias")
    listed = (
        [c.name.lower() for c in alias.args.get("columns") or []] if isinstance(alias, sqlglot.exp.TableAlias) else []
    )
    if column in listed:
        return True
    if not isinstance(source, sqlglot.exp.Subquery):
        return False
    # ``((SELECT 1 AS ssn) y(a)) x``: an inner item with its own alias is a FROM
    # item in parentheses, with the columns its alias gives it, not x's query.
    body = source.this
    while isinstance(body, (sqlglot.exp.Subquery, sqlglot.exp.Paren)) and body.args.get("alias") is None:
        body = body.this
    # sqlglot's Subquery is itself a Query, and would answer for the query it wraps.
    if isinstance(body, sqlglot.exp.Subquery) or not isinstance(body, sqlglot.exp.Query):
        return False
    # A column list renames the leading columns; the rest keep their names.
    return any(
        (projection.alias if isinstance(projection, sqlglot.exp.Alias) else projection.name).lower() == column
        for projection in body.selects[len(listed) :]
        if isinstance(projection, sqlglot.exp.Alias | sqlglot.exp.Column)
        and not isinstance(projection.this, sqlglot.exp.Star)
    )


def _bind_relation(
    node: sqlglot.exp.Expression, ref: sqlglot.exp.Identifier, column: str | None = None
) -> _Binding | None:
    """Resolve ``ref`` (a table name or alias) as SQL does from ``node``.

    Walks outward through the enclosing SELECTs and returns the stored tables of
    the FROM/JOIN items declared under the name: several when ambiguous, none for
    a CTE or derived table.

    Without ``column`` (a whole-row reference, ``ref.*``) the walk ends at the
    first scope that declares the name on every engine
    (``identifiers_bind_everywhere``). With ``column``, the name read through
    ``ref``, it ends there only when that item is known to have the column
    (``_has_column``), and never for a reference standing in that scope's own
    FROM clause (a join condition, ``UNNEST``, ``LATERAL``). Which items such a
    reference sees depends on how the joins nest (``x, o JOIN b ON x.ssn = ...``
    is ``x, (o JOIN b ...)``: the condition does not see ``x``), and the parser
    flattens that away. ``c.ssn`` inside ``(SELECT c.ssn FROM orders c)`` under an
    outer ``FROM customers c`` reads ``customers.ssn`` on Trino when ``orders``
    has no such column, which cannot be told without the schema, so the tables of
    every enclosing declaration are returned.

    A declaration matching only case-insensitively (``"C"`` for ``c``) binds on
    Trino but not on Postgres, so its tables are added and the walk goes on; when
    only such declarations are met ``on_every_engine`` is False, and the caller
    adds every table of that name or alias. Returns None when no enclosing scope
    declares the name in any spelling: the name is then no relation the reference
    can see.

    A non-LATERAL derived table cannot see its sibling FROM items, and a CTE's
    body cannot see the FROM items of the query its WITH belongs to, so a
    reference inside either binds further out.
    """
    folded = ref.this.lower()
    candidates: set[str] = set()
    declared = exact = False
    item: sqlglot.exp.Expression | None = None
    child: sqlglot.exp.Expression = node
    scope = node.parent
    while scope is not None:
        inside_derived_table = (
            isinstance(child, (sqlglot.exp.From, sqlglot.exp.Join))
            and item is child.this
            and isinstance(item, sqlglot.exp.Subquery)
        )
        inside_own_cte = isinstance(child, sqlglot.exp.With)
        if isinstance(scope, sqlglot.exp.Select) and not inside_derived_table and not inside_own_cte:
            in_from_clause = isinstance(child, (sqlglot.exp.From, sqlglot.exp.Join))
            settled = False
            for source in _relation_sources(scope):
                names = _relation_names(source)
                if not any(name.this.lower() == folded for name in names):
                    continue
                declared = True
                candidates |= _source_tables(source)
                # An alias hides a stored table's own name (``orders`` in ``FROM orders o``
                # binds further out), so only the first name, the alias when there is one,
                # can end the walk; the own name still charges its table.
                bound = identifiers_bind_everywhere(names[0], ref)
                exact = exact or bound
                known = column is None or _has_column(source, column)
                settled = settled or (bound and known and not in_from_clause)
            if settled:
                break
        item, child, scope = child, scope, scope.parent
    return _Binding(candidates, on_every_engine=exact) if declared else None


def _unattributed_relation(parsed: sqlglot.exp.Expression) -> str | None:
    """The first relation in ``parsed`` that names no stored table, or None.

    Table functions (``TABLE(pg.system.query(query => '...'))``, ``OPENQUERY``,
    a user-defined function in FROM) read tables the statement does not name,
    so no table or column check can see them. The safety check refuses them in
    every dialect (``coa_common.sql_safety.table_source_reason``); the
    authorization and namespace-scope checks refuse them too, rather than
    skipping a nameless Table node.
    """
    for node in parsed.walk():
        reason = table_source_reason(node)
        if reason is not None:
            return reason
    return None


@dataclass(frozen=True)
class _QueryRefs:
    """Table and column references extracted from a SQL statement.

    All table names are bare (last identifier component) to match the
    grant profile's allowlist/denylist keys. Columns are grouped by their
    resolved table; unqualified columns are tracked separately because they
    may belong to any in-scope table (evaluated fail-closed). The same set holds
    every name read through a qualifier that is no relation in scope, and the
    first part of every dotted name (``pii`` in ``pii.ssn``), which the engine
    reads as a column when no relation of that name has the column asked for.
    """

    tables: frozenset[str]
    columns_by_table: dict[str, set[str]]
    unqualified_columns: frozenset[str]
    star_tables: frozenset[str]
    bare_star: bool
    # One entry per distinct real-table reference.
    table_refs: frozenset[_TableRef] = frozenset()
    # Tables whose name or alias is used as a value (a whole-row reference such as
    # ``SELECT c FROM customers c``); like ``c.*``, it exposes every column.
    whole_row_tables: frozenset[str] = frozenset()
    # Tables given a column alias list (``customers AS x(id, s)``), which renames
    # their columns by position, so a denied column can be read under another name.
    renamed_tables: frozenset[str] = frozenset()
    # Tables read as of an earlier version (``customers FOR VERSION AS OF 42``). A lake
    # engine answers such a read with the columns the table had then: a column since
    # renamed to a denied name is returned under its old one.
    versioned_tables: frozenset[str] = frozenset()
    # Set when the statement holds a construct that reads columns it does not
    # name; the value says which, as the denial reason words it. NATURAL JOIN joins
    # on every column the two sides share. MATCH_RECOGNIZE qualifies columns with
    # pattern variables that are no FROM items, and ALL ROWS PER MATCH returns
    # every input column. PIVOT / UNPIVOT returns the columns it does not
    # aggregate, under an alias that is no FROM item either.
    unnamed_column_read: str | None = None
    # Set when a relation names no stored table (a table function or pass-through
    # query): the label from ``table_source_reason``, and every other field is empty.
    unattributed_relation: str | None = None


@dataclass(frozen=True)
class FirewallResult:
    """Outcome of a SQL firewall evaluation.

    Attributes:
        denied: True if the query was blocked by the firewall.
        authorized_sql: The SQL authorized for execution, and the text to run:
            the input, or the input with a table alias renamed where it collided
            with an output column (``alias_collision``). Every check was made on
            this text, and on the input.
        reason: Human-readable denial reason, or None if allowed.
    """

    denied: bool
    authorized_sql: str
    reason: str | None = None
    # Set on a denial that is about the statement, not the caller (see
    # :class:`StatementRefusal`); None on an allow and on every access denial.
    not_a_data_query: StatementRefusal | None = None

    def __post_init__(self) -> None:
        """A statement refusal is a denial: the kind can never ride on an allowed statement."""
        if self.not_a_data_query is not None and not self.denied:
            raise ValueError("not_a_data_query is only set on a denied result")


def statement_refusal(result: FirewallResult) -> StatementRefusal | None:
    """The :class:`StatementRefusal` kind of ``result``, or None for an allow or an access denial.

    The one question the query paths ask before they treat a denial as terminal.
    Only a member of the enum answers it: anything else on the field (a kind
    this code does not know, a test double) is not a statement refusal, so the
    denial stays terminal.
    """
    kind = getattr(result, "not_a_data_query", None)
    return kind if isinstance(kind, StatementRefusal) else None


class SQLFirewall:
    """Safety and authorization gate for SQL execution.

    Safety checks are always enforced (statement type, dangerous functions).
    Authorization enforces table/column access from the caller's grant profile
    (``tableAllowlist`` / ``columnDenylist``) and fails closed on parse errors.

    A ``CedarAuthorizer`` adds a namespace-level policy gate that runs
    AFTER the structural checks pass (an additional deny, never a relaxation).
    The default is the REAL ``cedarpy``-backed ``RealCedarAuthorizer`` (evaluates
    ``query`` on the namespace vs the caller's Roles-table role policies, and
    denies when none is available); set ``SCL_DISABLE_CEDAR=true`` to swap in
    ``NullCedarAuthorizer`` (opt-out of the policy layer only — structural checks
    still apply).
    """

    def __init__(self, cedar_authorizer: CedarAuthorizer | None = None):
        """Select the Cedar authorizer used for the namespace policy gate.

        Args:
            cedar_authorizer: Explicit authorizer to use. When None, a
                ``NullCedarAuthorizer`` is used if ``SCL_DISABLE_CEDAR`` is set,
                otherwise the real ``cedarpy``-backed authorizer.
        """
        if cedar_authorizer is not None:
            self._cedar: CedarAuthorizer = cedar_authorizer
        elif os.environ.get("SCL_DISABLE_CEDAR", "").lower() == "true":
            self._cedar = NullCedarAuthorizer()
        else:
            self._cedar = RealCedarAuthorizer()

    def check_statement_type(self, sql: str) -> None:
        """Cheap, dialect-independent safety gate: reject blocked statement types.

        Matches leading DDL/DML keywords (DROP/INSERT/UPDATE/DELETE/…) via regex
        WITHOUT parsing, so it can run before any dialect is known (e.g. before a
        source lookup on the direct-JDBC path). ``validate`` calls this first; it is
        also exposed so callers that must fail-fast on a dangerous statement before
        resolving the engine/dialect can gate cheaply.

        Raises:
            UnsafeSQLError: If the statement type is not allowed.
        """
        stripped = _COMMENT_PATTERN.sub(" ", sql).strip()
        if _BLOCKED_STATEMENTS.match(stripped):
            raise UnsafeSQLError("Statement type not allowed")

    def validate(self, sql: str, dialect: str = "trino") -> None:
        """Validate SQL safety: only SELECT/set-operations allowed, no dangerous functions.

        Uses an allowlist approach (safer than denylist): only explicitly permitted
        statement types pass. Additionally walks the full AST to reject data-modifying
        nodes hidden inside CTEs or subqueries (defense-in-depth).

        ``dialect`` is the sqlglot read-dialect for parsing. It defaults to ``"trino"``
        (the VKG/NL-generated SQL the firewall usually sees). Callers that validate SQL
        already transpiled to an engine dialect (e.g. the direct-JDBC path, which
        re-transpiles to postgres/redshift before execution) must pass the
        matching dialect so a valid engine statement isn't rejected as unparseable.

        Raises:
            UnsafeSQLError: If SQL is not a safe read-only statement.
        """
        self._parse_validated(sql, dialect)

    def _parse_validated(self, sql: str, dialect: str) -> sqlglot.exp.Expression:
        """Run every :meth:`validate` check and return the parsed statement."""
        self.check_statement_type(sql)
        if contains_mysql_executable_comment(sql, dialect):
            raise UnsafeSQLError("MySQL executable comments are not allowed")

        try:
            parsed = sqlglot.parse_one(sql, read=dialect)
        except (sqlglot.errors.SqlglotError, RecursionError) as e:
            raise UnsafeSQLError("Failed to parse SQL statement") from e

        if not isinstance(parsed, _SAFE_STATEMENT_TYPES):
            raise UnsafeSQLError(f"Only SELECT statements are allowed, got: {type(parsed).__name__}")

        shape_error = executable_select_shape_error(parsed)
        if shape_error:
            raise UnsafeSQLError(shape_error)

        # Deep scan: reject data-modifying nodes hidden anywhere in the AST
        # (e.g. data-modifying CTEs, SELECT INTO, DML inside subqueries).
        for node in parsed.walk():
            if isinstance(node, _DATA_MODIFYING_NODES):
                raise UnsafeSQLError(f"Data-modifying operation '{type(node).__name__}' found inside statement")
            dangerous_reason = dangerous_sql_ast_reason(node, dialect, sql)
            if dangerous_reason:
                raise UnsafeSQLError(f"Unsafe operation '{dangerous_reason}' found inside statement")

        # The same judgment wherever a statement is checked: here, on the text the
        # router wrote for an engine, and in each executor (``blocked_function_reason``).
        for func in parsed.find_all(sqlglot.exp.Func):
            blocked = blocked_function_reason(func, dialect)
            if blocked:
                refusal = UnsafeSQLError(f"Function not allowed: {blocked}")
                refusal.blocked_function = blocked
                raise refusal
        return parsed

    def evaluate(
        self,
        sql: str,
        profile: dict[str, Any] | None = None,
        namespace: str = "",
        dialect: str = "trino",
        *,
        identifier_comparison: IdentifierComparison | None = None,
        registered_relations: RegisteredRelations | None = None,
    ) -> FirewallResult:
        """Validate safety, then enforce table/column authorization.

        Evaluates each referenced table against the caller's grant profile:
        every table must be in ``tableAllowlist`` (when set), and no referenced
        column may appear in ``columnDenylist`` for its table. When the profile
        carries no data-access restrictions the query is allowed (namespace and
        action authorization is enforced upstream at the API Gateway authorizer).

        Comparisons are case-insensitive (see ``_normalized_table_allowlist``).

        A statement that passes is repaired where Trino would reject it (a
        table alias that is also an output column and qualifies a sort key, see
        ``alias_collision``). The repaired text passes every check again and is
        returned as ``authorized_sql``; a caller runs that text, never ``sql``.
        So a statement runs only if it is allowed both as written and as it runs.

        Args:
            sql: The SQL statement to evaluate.
            profile: Caller's authorization profile. Recognized keys:
                ``tableAllowlist`` (list[str]) and ``columnDenylist``
                (dict[str, list[str]]).
            namespace: Namespace evaluated by the Cedar policy gate.
            dialect: sqlglot read-dialect used to parse ``sql``, and so the
                reading that is authorized: run the authorized SQL only where it
                is read in this dialect. Defaults to ``"trino"``, the dialect
                every executor reads NL/VKG SQL in.
            identifier_comparison: How the engines the statement can reach compare
                names (``identifier_rules.identifier_comparison_for``). Read only
                for a grant with a ``columnDenylist``. Not given, or not a declared
                rule: the strict one, comparison by collation.
            registered_relations: What the data domain registered of the relations
                the statement names (``registered_relations.registered_relations_for``).
                Read only for a grant with a ``tableAllowlist`` or a ``columnDenylist``:
                such a caller reads registered and approved relations only. Not
                given: every statement of such a grant is denied.

        Returns:
            FirewallResult indicating whether the query is allowed.

        Raises:
            UnsafeSQLError: If SQL fails safety validation (incl. parse errors).
        """
        # One parse feeds every check below (safety, allowlist, denylist, Cedar):
        # a second parse in another dialect could read a construct such as a
        # nested block comment differently and hide a table or column from them.
        profile = profile or {}
        comparison = (
            identifier_comparison
            if isinstance(identifier_comparison, IdentifierComparison)
            else IdentifierComparison.BY_COLLATION
        )
        restricted = restricts_data(profile)
        try:
            parsed = self._parse_validated(sql, dialect)
        except UnsafeSQLError as unsafe:
            if unsafe.blocked_function:
                # A blocked function is "unsafe", so a query path leaves the statement and
                # the request may still end well: nothing else records the attempt. One
                # event per attempt, from every path, for a log metric to count.
                logger.warning(
                    "sql_firewall_blocked_function",
                    function=unsafe.blocked_function,
                    restricted=restricted,
                    security_event="blocked_function_attempt",
                )
            raise
        except Exception as error:
            # The parser gave up in a way of its own (an ``IndexError`` on some call
            # forms). Nothing was read, so nothing can be shown to stay inside a
            # restriction: a denial for a restricted caller; for anyone else the error is raised.
            if not restricted:
                raise
            logger.warning("sql_firewall_parser_failed", error=type(error).__name__)
            return self._deny(_UNREADABLE_REASON)

        relations = (
            registered_relations
            if isinstance(registered_relations, RegisteredRelations)
            else RegisteredRelations.unknown()
        )
        if not restricted:
            return self._judge(sql, parsed, profile, namespace, dialect, comparison, relations)
        try:
            return self._judge(sql, parsed, profile, namespace, dialect, comparison, relations)
        except UnsafeSQLError:
            raise
        except Exception as error:
            # A check that fails on a statement has not shown it to stay inside the grant.
            logger.warning("sql_firewall_check_failed", error=type(error).__name__)
            return self._deny(_UNREADABLE_REASON)

    def _judge(
        self,
        sql: str,
        parsed: sqlglot.exp.Expression,
        profile: dict[str, Any],
        namespace: str,
        dialect: str,
        comparison: IdentifierComparison,
        relations: RegisteredRelations,
    ) -> FirewallResult:
        """:meth:`evaluate` for a statement that parsed and passed the safety checks."""
        # Authorization first: the grant's table and column restrictions and the
        # policy. Whatever they deny ends the request, for every caller alike.
        result = self._authorize(sql, parsed, profile, namespace, dialect, comparison, relations)
        if result.denied:
            return result
        # Only a statement allowed as written is repaired, and the repaired text
        # goes through the same checks: writing it back out must not turn a
        # statement that is refused into one that passes, and the statement that
        # runs must pass them itself.
        repaired = disambiguate_table_aliases(parsed, dialect)
        if repaired is not None:
            sql = repaired
            parsed = self._parse_validated(sql, dialect)
            result = self._authorize(sql, parsed, profile, namespace, dialect, comparison, relations)
            if result.denied:
                return result
        # Then the schema-echo guard, on a statement the caller is allowed to run.
        # A statement that reads no table (``SELECT 'a' UNION ALL SELECT 'b'``),
        # or projects only constants (``SELECT 'customer_id' FROM orders``),
        # answers no data question; for a schema-blind caller it is only a way to
        # return schema names from the generation prompt as row values. Refused unless the caller
        # holds viewSource (a source viewer never reaches the echo analysis).
        # The one exception is the writer's NOT_ANSWERABLE refusal row, matched
        # by its exact statement shape: its message is a constant result column,
        # so the response scrub redacts any schema name in it for this caller.
        #
        # The order matters. This refusal is the one a query path may walk away
        # from (``StatementRefusal``); were it decided before the checks above, a
        # constant projection over a table or column outside the grant
        # (``SELECT 'x' FROM customers`` under ``tableAllowlist: ["orders"]``)
        # would be walked away from instead of ending the request with 403.
        if not is_bare_not_answerable_sql(sql) and not self._source_visible(namespace, profile):
            echo = _schema_echo_refusal(parsed)
            if echo is not None:
                return self._deny(echo[0], not_a_data_query=echo[1])
        return result

    def _authorize(
        self,
        sql: str,
        parsed: sqlglot.exp.Expression,
        profile: dict[str, Any],
        namespace: str,
        dialect: str,
        comparison: IdentifierComparison = IdentifierComparison.BY_COLLATION,
        relations: RegisteredRelations | None = None,
        *,
        policy: bool = True,
    ) -> FirewallResult:
        """The grant's table and column restrictions, then the Cedar policy, for a validated statement.

        Every denial from here is an access denial (never a ``StatementRefusal``).
        ``policy=False`` leaves the Cedar policy out: for the text an executor is
        about to send, whose statement the policy already allowed (its tables may
        since have been given a catalog, which a table-scoped policy does not name).
        """
        allowlist_raw = profile.get(_TABLE_ALLOWLIST_KEY)
        denylist_raw = profile.get(_COLUMN_DENYLIST_KEY)

        # Fail-closed type validation — malformed grant profiles must not silently
        # iterate over characters of a string or raise AttributeError downstream.
        if allowlist_raw is not None and not isinstance(allowlist_raw, (list, tuple)):
            return self._deny("Invalid tableAllowlist format: expected list")
        if denylist_raw is not None and not isinstance(denylist_raw, dict):
            return self._deny("Invalid columnDenylist format: expected mapping")

        try:
            allowlist = _normalized_table_allowlist(allowlist_raw)
        except TypeError:
            return self._deny("Invalid tableAllowlist format: non-iterable members")

        denylist: dict[str, set[str]] = {}
        # The denied names as a reference would spell them, per key: what is checked for plainness.
        denied_as_named: dict[str, set[str]] = {}
        if denylist_raw:
            for table, cols in denylist_raw.items():
                if not isinstance(cols, (list, tuple, set, frozenset)):
                    return self._deny(f"Invalid columnDenylist format for table '{table}': expected list")
                # Keys differing only in case, quoting or the root catalog name one
                # table (a group grant and a personal grant): their columns add up.
                # A column is denied under its name as written and without the blanks and
                # quotes around it: ``[ssn]`` may be the column's own name or ``ssn`` in brackets.
                denylist.setdefault(_grant_table_key(table), set()).update(
                    name for c in cols for name in (str(c).lower(), _grant_name(c))
                )
                denied_as_named.setdefault(_grant_table_key(table), set()).update(_grant_name(c) for c in cols)

        # Before anything reads the statement's tables: the allowlist, the
        # denylist and the policy would all be answered from a tree that lacks
        # the table a ``TABLE name`` query reads.
        if _holds_table_keyword(sql, dialect):
            return self._deny(_UNREADABLE_REASON)

        # No table/column restrictions on this grant (an empty allowlist is a
        # restriction); the Cedar gate below still runs.
        if allowlist is None and not denylist:
            logger.info("sql_firewall_evaluate", decision="allow", restricted=False)
            return self._apply_cedar(sql, namespace, profile, parsed)

        refs = self._refs_from_ast(parsed)
        if refs.unattributed_relation is not None:
            # The label names the construct (``TableFunction(TABLE(system.query))``),
            # never the SQL text.
            logger.warning("sql_firewall_unattributed_relation", reason=refs.unattributed_relation)
            return self._deny(
                f"Query reads a relation the firewall cannot attribute to stored tables: {refs.unattributed_relation}"
            )

        # The engine may be handed the text, and the checks below read the tree: a
        # query the parser dropped from it is one they never see.
        if _unread_query(sql, parsed, dialect):
            logger.warning("sql_firewall_unread_query")
            return self._deny(_UNREADABLE_REASON)
        # ``DEFAULT(ssn)``: the parser has no call for a word it keeps as a keyword and
        # reads a column ``default`` given the output names ``(ssn)``. An engine reads a
        # call, with ``ssn`` as its argument, and no function check sees its name.
        if parsed.find(sqlglot.exp.Aliases) is not None:
            logger.warning("sql_firewall_call_read_as_names")
            return self._deny(_UNREADABLE_REASON)

        # The grant names relations, and the engine holds more of them than the data
        # domain ever scanned: a view that returns ``ssn`` as ``tax_code``, a copy of a
        # restricted table. None of the grant's entries names such a relation, so a
        # restricted caller reads only what a steward approved in the data domain's
        # sources (``registered_relations``), in every position of the statement.
        registry = relations if relations is not None else RegisteredRelations.unknown()
        views: dict[tuple[str, str, str], RegisteredRelation] = {}
        matched: list[RegisteredRelation] = []
        for table in real_tables(parsed):
            unregistered, registered = registry.match(table, comparison)
            if unregistered is not None:
                logger.warning("sql_firewall_unregistered_relation", table=table.name.lower()[:200])
                return self._deny(unregistered)
            # Every view the reference may read, by the schema it is registered in: a
            # name written without a schema resolves in whichever schema the engine
            # finds first, and an entry for one schema's view says nothing of another's.
            views.update({(r.catalog, r.database, r.table): r for r in registered if r.is_view})
            matched.extend(registered)

        # A system catalog or a metadata table describes, or samples, tables that a
        # column denylist does not name (``pg_stats``, ``"customers$files"``). With a
        # table allowlist the grant decides: such a relation runs only if it is listed.
        if allowlist is None:
            for table in real_tables(parsed):
                system = system_relation_name(table.name, table.catalog, table.db)
                if system is not None:
                    return self._deny(f"System or metadata relation not available under a column restriction: {system}")

        # Table allowlist — every referenced table must be permitted, by a bare
        # entry for its name (which covers every table of that name, in any
        # database) or by a ``database.table`` entry naming the database the
        # reference names. Two databases can hold a table of the same name, and
        # only the qualified entry tells them apart. Both sides are lower-cased.
        if allowlist is not None:
            unauthorized = {
                ref.qualified or ref.table
                for ref in refs.table_refs
                # ``qualified`` is "" for a reference naming no database; an entry
                # that normalizes to nothing (" ", '""') names no table either.
                if ref.table not in allowlist and (not ref.qualified or ref.qualified not in allowlist)
            }
            if unauthorized:
                return self._deny(f"Access denied to table(s): {', '.join(sorted(unauthorized))}")
            # Entries are read without case, which is right for a name an engine
            # lower-cases. A relation registered with a capital (``"ORDERS"`` beside
            # ``orders`` on PostgreSQL) is another relation than its lower-case twin:
            # it is listed only by an entry that spells it as it is registered.
            as_written = _entries_as_written(allowlist_raw)
            twins = sorted(
                f"{relation.database}.{relation.table}"
                for relation in matched
                if (relation.table, relation.database) != (relation.table.lower(), relation.database.lower())
                and not {relation.table, f"{relation.database}.{relation.table}"} & as_written
            )
            if twins:
                return self._deny(
                    f"Access denied to table(s): {', '.join(twins)} (registered with capitals: "
                    "the table list has to spell the name as it is registered)"
                )

        # Column denylist — per-table evaluation of referenced columns
        # (keys/values lower-cased to match refs), for every reference a key
        # covers (`_denylist_key_covers`). Columns are grouped by bare table, so
        # with both same-named tables in one statement a qualified key is checked
        # against the columns of either (fails closed).
        # Names are compared lower-cased and folded (`_key_readings`):
        # ``ｃustomers`` and ``"customers "`` are ``customers`` to an engine that
        # compares by collation, ``cuſtomers`` to Trino.
        restricted_names: list[str] = []
        # Every denied name, in each spelling it is denied under, of the tables the statement reads.
        denied_here: set[str] = set()
        for key, denied_columns in denylist.items():
            for ref in sorted(refs.table_refs):
                # ``"customers$files"`` holds each column's bounds per data file and
                # ``"customers$partitions"`` its minimum and maximum: values of the
                # denied columns of ``customers``, whoever listed the metadata table.
                if _key_covers(key, ref.table, ref.database):
                    reason = self._evaluate_columns(ref.table, denied_columns, refs)
                    if denied_columns:
                        restricted_names.extend(sorted(denied_as_named[key]))
                        denied_here |= denied_columns
                elif denied_columns and (base := _key_covers_base_of(key, ref.table, ref.database)):
                    reason = f"Access denied: metadata table '{ref.table}' may expose restricted columns of '{base}'"
                else:
                    continue
                if reason:
                    return self._deny(reason)

        # The names the checks above compared are those of the tree. A denied name
        # that stands in the text and not in the tree is one the engine may still read.
        if denied_here:
            lost = _restricted_name_outside_the_tree(sql, parsed, dialect, denied_here)
            if lost is not None:
                logger.warning("sql_firewall_restricted_name_outside_the_tree")
                return self._deny(
                    f"Access denied: the restricted column name '{lost}' is written where the statement's "
                    "reading holds no name, so what the engine reads there cannot be checked"
                )

        # A registered view returns columns of the relations it reads, under names of
        # its own: which ones is not known here. With a column restriction the grant
        # has to say what is denied on the view itself (an entry for it, which may
        # deny nothing); without an entry the view is closed to this caller. The
        # entry has to name the view as it is registered (`entry_names_view`): a key
        # is read widely where it denies, and an entry for the table ``customers``
        # must not open a view ``reporting.customers``.
        if denylist_raw:
            for _, view in sorted(views.items()):
                if not any(entry_names_view(key, view) for key in denylist_raw):
                    name = f"{view.database}.{view.table}"
                    return self._deny(
                        f"Access denied: '{name}' is a view, "
                        "and the column restriction has no entry for it. "
                        "Which columns of other tables a view returns is not known to the data domain: "
                        f"add an entry named '{name}' to the grant, with the columns it denies (or none)"
                    )

        # What no reading above can compare: a name too long, or one that only an
        # engine comparing by case tells apart from the grant's names.
        restricting_keys = [key for key, denied_columns in denylist.items() if denied_columns]
        if restricting_keys:
            incomparable = _incomparable_name(
                parsed,
                comparison,
                grant_names=[part for key in restricting_keys for part in key.split(".") if part],
                restricted_names=restricted_names,
                reads_restricted_table=bool(restricted_names),
            )
            if incomparable:
                return self._deny(incomparable)

        # A function can read what its argument names (``query_to_xml('select ...')``,
        # ``table_to_xml('customers', ...)``): a string in the tree, so no check
        # above sees it. Under a restriction only a listed function runs.
        for func in parsed.find_all(sqlglot.exp.Func):
            unlisted = unlisted_function(func)
            if unlisted is not None:
                logger.warning("sql_firewall_unlisted_function", function=unlisted)
                return self._deny(f"Function not available under a table or column restriction: {unlisted}")
        # ``a OPERATOR(reporting.+) b`` calls whatever function that schema's operator stands for.
        if parsed.find(sqlglot.exp.Operator) is not None:
            return self._deny("Function not available under a table or column restriction: OPERATOR()")

        # A table name the engines read two ways, as a CTE of the statement and as a stored table,
        # was judged above as the stored table, and that reading is allowed. The statement is still
        # not one this caller runs: each CTE is written under a name of its own (``engine_text``),
        # and the engines that read the CTE there would then read the stored table. Said here, with
        # the way to write it, where the writing would only say that it cannot be done.
        for table in parsed.find_all(sqlglot.exp.Table):
            two_ways = read_two_ways(table)
            if two_ways is not None:
                logger.warning("sql_firewall_table_read_two_ways")
                return self._deny(
                    "Not available under a table or column restriction: a table name that some database "
                    f"engines read as a common table expression and others as a stored table. {two_ways}"
                )

        # What runs for this caller is written from this tree (``judged_statement``). A
        # part the writer is not known to write as the checks above read it is refused.
        unrecognized = unrecognized_part(parsed)
        if unrecognized is not None:
            logger.warning("sql_firewall_unrecognized_part", part=unrecognized)
            return self._deny(f"Not available under a table or column restriction: {unrecognized}")

        logger.info("sql_firewall_evaluate", tables=sorted(refs.tables), decision="allow", restricted=True)
        if not policy:
            return FirewallResult(denied=False, authorized_sql=sql)
        return self._apply_cedar(sql, namespace, profile, parsed)

    def judge_for_engine(
        self,
        tree: sqlglot.exp.Expression,
        text: str,
        profile: dict[str, Any] | None,
        namespace: str = "",
        dialect: str = "trino",
        *,
        identifier_comparison: IdentifierComparison | None = None,
        registered_relations: RegisteredRelations | None = None,
    ) -> FirewallResult:
        """Judge the statement an executor is about to hand an engine, for a restricted caller.

        ``tree`` is the tree the executor wrote for its engine and ``text`` what it
        wrote from it (``engine_text.write_for_engine``): the judged statement with
        the row cap, the catalogs and schemas and what the engine's adapter did to
        it, in ``dialect``, the one the engine reads. ``registered_relations`` are
        those of the source it runs on. Decided here:

        * ``text`` is what the writer writes for ``tree``, and holds nothing the
          tree does not (no comment, no bare word that is not one of its names,
          no ``SELECT`` that is not one of its queries);
        * ``tree`` passes the grant's table and column restrictions, as any
          statement has to. The checks that compare a statement's text with its
          tree compare this text with this tree.

        The text is not read to learn what it reads: what is judged is the tree
        it was written from. Allowed: ``authorized_sql`` is ``text``, unchanged;
        the executor hands the driver that text. The Cedar policy and the
        schema-echo guard were decided by :meth:`evaluate` and are not asked again.

        Never raises: a statement that cannot be checked is a denial. A caller
        without a restriction has no business here and is denied as well.
        """
        profile = profile or {}
        if not restricts_data(profile):
            return self._deny("Access denied: no table or column restriction to judge the statement by")
        comparison = (
            identifier_comparison
            if isinstance(identifier_comparison, IdentifierComparison)
            else IdentifierComparison.BY_COLLATION
        )
        relations = (
            registered_relations
            if isinstance(registered_relations, RegisteredRelations)
            else RegisteredRelations.unknown()
        )
        try:
            if tree.sql(dialect=dialect, **writing_options(judged=True)) != text:
                logger.warning("sql_firewall_engine_text_not_of_its_tree", dialect=dialect)
                return self._deny(_NOT_AS_WRITTEN_REASON)
            more = more_than_the_tree(text, tree, dialect)
            if more is not None:
                logger.warning("sql_firewall_engine_text_holds_more", what=more, dialect=dialect)
                return self._deny(_NOT_AS_WRITTEN_REASON)
            result = self._authorize(text, tree, profile, namespace, dialect, comparison, relations, policy=False)
        except Exception as error:
            logger.warning("sql_firewall_engine_text_unreadable", error=type(error).__name__, dialect=dialect)
            return self._deny(_UNREADABLE_REASON)
        return result

    def authorize_namespace(self, namespace: str, profile: dict[str, Any] | None = None) -> FirewallResult:
        """Coarse namespace admission gate (Cedar only), independent of any SQL.

        Answers "may this principal query in this namespace at all?" — the same
        ``SCL::Action::"query"`` decision the SQL path applies, but for retrieval
        surfaces that never build SQL and so never reach :meth:`evaluate`: the
        isolated ``kbSearch`` / ``graphTraverse`` / ``translate`` actions and the
        Tier-3 retrieval/synthesis path. This is their ONLY namespace
        authorization point; without it any authenticated IdP user could read any
        namespace's chunks, graph and synthesized answers (CWE-862).

        Fails CLOSED: an evaluator error denies, and (in prod) a caller with no
        resolved roles denies — the posture is owned by the ``CedarAuthorizer``.
        ``authorized_sql`` is empty because there is no SQL on this path.
        """
        ns = namespace or str((profile or {}).get("namespace", ""))
        reason = self._cedar_gate(ns, profile or {}, tables=[])
        if reason is not None:
            logger.warning("namespace_authorize_denied", namespace=ns, reason=reason)
            return FirewallResult(denied=True, authorized_sql="", reason=reason)
        return FirewallResult(denied=False, authorized_sql="")

    def can_view_source(self, namespace: str, profile: dict[str, Any] | None = None) -> bool:
        """Whether the principal holds ``viewSource`` (gates the SQL artifact)."""
        # A lambda so a missing method surfaces inside the probe (and fails closed).
        return self._probe_view(
            lambda **kw: self._cedar.can_view_source(**kw), "cedar_view_source_error", namespace, profile
        )

    def can_view_ontology(self, namespace: str, profile: dict[str, Any] | None = None) -> bool:
        """Whether the principal holds ``viewOntology`` (gates the SPARQL artifact)."""
        return self._probe_view(
            lambda **kw: self._cedar.can_view_ontology(**kw), "cedar_view_ontology_error", namespace, profile
        )

    def can_manage_namespace(self, namespace: str, profile: dict[str, Any] | None = None) -> bool:
        """Whether the principal holds ``manageNamespace`` (decides who reads a namespace's whole trace history).

        Through the same fail-closed probe as the two schema-view questions: an
        authorizer without the method, or any evaluator error, answers False.
        """
        return self._probe_view(
            lambda **kw: self._cedar.can_manage_namespace(**kw), "cedar_manage_namespace_error", namespace, profile
        )

    def _source_visible(self, namespace: str, profile: dict[str, Any]) -> bool:
        """``viewSource`` for this request: the entrypoint's resolved decision, else a fail-closed probe."""
        ns = namespace or str(profile.get("namespace", ""))
        vis = request_schema_visibility(ns)
        return vis.source if vis is not None else self.can_view_source(ns, profile)

    def _probe_view(
        self, probe: Callable[..., bool], error_event: str, namespace: str, profile: dict[str, Any] | None
    ) -> bool:
        """Ask the single ``CedarAuthorizer`` a schema-view question, failing CLOSED.

        Shares the query gate's policy source. The namespace falls back to the
        profile's when not passed. Any evaluator error returns False, so the
        artifact is withheld on error rather than leaked.
        """
        ns = namespace or str((profile or {}).get("namespace", ""))
        try:
            return bool(probe(namespace=ns, profile=profile or {}))
        except Exception as exc:
            logger.warning(
                error_event,
                namespace=ns,
                error=type(exc).__name__,
                error_msg=str(exc),
                exc_info=True,
            )
            return False

    def _apply_cedar(
        self, sql: str, namespace: str, profile: dict[str, Any], parsed: sqlglot.exp.Expression
    ) -> FirewallResult:
        """Apply the Cedar policy gate as a final authorization step.

        Runs AFTER structural checks pass. Fails CLOSED: any evaluator exception
        denies (never silently allows). ``parsed`` is the statement
        :meth:`evaluate` already validated.
        """
        ns = namespace or str(profile.get("namespace", ""))
        reason = self._cedar_gate(ns, profile, tables=_cedar_table_names(self._tables_from_ast(parsed)))
        if reason is not None:
            return self._deny(reason)
        return FirewallResult(denied=False, authorized_sql=sql)

    def _cedar_gate(self, namespace: str, profile: dict[str, Any], tables: list[str]) -> str | None:
        """Run the Cedar policy decision. Returns a deny REASON, or None if allowed.

        Shared by :meth:`_apply_cedar` and :meth:`authorize_namespace`; fails
        closed on evaluator error.
        """
        try:
            decision = self._cedar.authorize(namespace=namespace, profile=profile, tables=tables)
        except Exception as exc:
            # Security-critical path: log full diagnostics server-side (the deny
            # reason returned to the caller stays generic).
            logger.warning(
                "cedar_authorize_error",
                namespace=namespace,
                table_count=len(tables),
                error=type(exc).__name__,
                error_msg=str(exc),
                exc_info=True,
            )
            return "Authorization policy evaluation failed"
        if not decision.allowed:
            return decision.reason or "Access denied by policy"
        return None

    @staticmethod
    def _deny(reason: str, *, not_a_data_query: StatementRefusal | None = None) -> FirewallResult:
        """Build a denial result and log it at WARN level.

        An access denial unless ``not_a_data_query`` names one of the
        :class:`StatementRefusal` kinds. No default kind, on purpose: a new call
        site that passes nothing ends the request.
        """
        logger.warning(
            "sql_firewall_evaluate",
            decision="deny",
            reason=reason,
            not_a_data_query=not_a_data_query.value if not_a_data_query else None,
        )
        return FirewallResult(denied=True, authorized_sql="", reason=reason, not_a_data_query=not_a_data_query)

    @staticmethod
    def _evaluate_columns(table: str, denied: set[str], refs: _QueryRefs) -> str | None:
        """Return a denial reason if the query exposes denied columns of ``table``.

        Fail-closed on ``SELECT *`` / ``table.*``, on a whole-row reference to
        ``table``, on a column alias list over it, on a read of an earlier version
        of it (``FOR VERSION AS OF``), and on a ``NATURAL JOIN``,
        ``MATCH_RECOGNIZE`` or ``PIVOT`` anywhere in the statement (cannot prove
        denied columns are excluded), and treats unqualified columns as
        potentially belonging to any in-scope table.
        """
        if not denied:
            return None
        if refs.bare_star or table in refs.star_tables:
            return f"Access denied: SELECT * may expose restricted columns of '{table}'"
        if table in refs.whole_row_tables:
            return f"Access denied: whole-row reference may expose restricted columns of '{table}'"
        if table in refs.renamed_tables:
            return f"Access denied: column alias list may rename restricted columns of '{table}'"
        if table in refs.versioned_tables:
            return f"Access denied: an earlier version of '{table}' may hold restricted columns under other names"
        if refs.unnamed_column_read:
            return f"Access denied: {refs.unnamed_column_read} restricted columns of '{table}'"
        # ``c.to_json`` is ``to_json(c)`` on PostgreSQL: a whole-row read written as a column.
        # Each name read from the table, with its fold: ``ｓｓｎ``, ``ſsn`` and
        # ``"ssn "`` are ``ssn`` to one engine or another (`identifier_rules`).
        read = {
            name: fold_identifier(name)
            for name in refs.columns_by_table.get(table, set()) | set(refs.unqualified_columns)
        }
        row_functions = {name for name, folded in read.items() if {name, folded} & ROW_FUNCTION_COLUMN_NAMES}
        if row_functions:
            return f"Access denied: '{sorted(row_functions)[0]}' may read the whole row of '{table}'"
        # A column the engine adds to every table can carry a value of one the grant denies:
        # ``"$path"`` and ``"$partition"`` hold the values of the partition columns (Trino's
        # lake connectors, Athena), ``IDENTITYCOL`` is SQL Server's name for the identity column,
        # ``_rowid`` MySQL's other name for an integer primary key.
        added = {name for name, folded in read.items() if _added_by_the_engine(name) or _added_by_the_engine(folded)}
        if added:
            return (
                f"Access denied: '{sorted(added)[0]}' is a column the engine adds to '{table}' "
                "and may hold values of its restricted columns"
            )
        denied_folded = {fold_identifier(name) for name in denied}
        blocked = {name for name, folded in read.items() if name in denied or folded in denied_folded}
        if blocked:
            cols = ", ".join(f"{table}.{c}" for c in sorted(blocked))
            return f"Access denied to column(s): {cols}"
        return None

    @staticmethod
    def validate_namespace_sql_scope(
        sql: str,
        *,
        native_databases: frozenset[str],
        federated_catalog_schemas: frozenset[tuple[str, str]],
        default_catalog: str,
        schema_only: bool = False,
        selected_source_schemas: frozenset[str] = frozenset(),
        dialect: str = "trino",
    ) -> bool:
        """Authorize qualified table references against one namespace's sources.

        Returns ``True`` when a query contains at least one catalog/database
        qualifier (and therefore needed this check), ``False`` for bare-table SQL.
        Bare names resolve through the executor's namespace-scoped query context;
        this method protects the attacker-controlled qualifiers that override it.

        ``information_schema`` is denied rather than treated as a normal schema:
        querying it under ``AwsDataCatalog`` can enumerate every Glue database the
        shared runtime role can see, including other namespaces' sources.

        ``dialect`` is the sqlglot read-dialect. It defaults to ``"trino"`` (the
        generation dialect); an executor that rewrites SQL into an engine dialect
        re-checks the final statement with that dialect, so the statement that
        runs is the statement that was authorized.
        """
        try:
            parsed = sqlglot.parse_one(sql, read=dialect)
        except (sqlglot.errors.SqlglotError, RecursionError) as exc:
            # The same set requires_namespace_scope_check routes here, so a token
            # error or a too-deep statement is a scope denial, not a raw exception.
            raise NamespaceSQLScopeError("Unable to verify SQL references") from exc
        if parsed is None:
            raise NamespaceSQLScopeError("Unable to verify SQL references")

        unattributed = _unattributed_relation(parsed)
        if unattributed is not None:
            # A pass-through query names its catalog in the function call
            # (``pg.system.query``), not as a table qualifier this check can pin,
            # and no namespace configuration makes it checkable.
            raise NamespaceSQLScopeError(
                f"Table functions and pass-through queries are not permitted: {unattributed}. "
                "Read from named source tables instead."
            )

        checked = False
        default_catalog_lc = (default_catalog or "AwsDataCatalog").lower()
        # A direct-JDBC two-part name is resolved by the selected connection, so
        # it must be authorized against that source's schemas — not the union of
        # schemas registered to other sources in the namespace. Three-part names
        # still use the namespace-wide catalog-pinned checks below.
        selected_source_schema_scope = {schema.lower() for schema in selected_source_schemas}

        for table in real_tables(parsed):
            catalog = (table.catalog or "").lower()
            database = (table.db or "").lower()
            if not catalog and not database:
                continue
            checked = True

            if database == "information_schema":
                raise NamespaceSQLScopeError("SQL reference is not available in the requested namespace")

            if schema_only and not catalog:
                # JDBC route, unqualified catalog: the selected connection supplies
                # the catalog, so authorize only schemas registered to that source.
                allowed = bool(database) and database in selected_source_schema_scope
            else:
                effective_catalog = catalog or default_catalog_lc
                if effective_catalog == AWS_DATA_CATALOG:
                    allowed = bool(database) and database in native_databases
                else:
                    allowed = bool(database) and (effective_catalog, database) in federated_catalog_schemas
            if not allowed:
                # Name the rejected reference so the denial is diagnosable.
                rejected = (
                    f'"{database}"."{table.name.lower()}"'
                    if schema_only and not catalog
                    else f'"{catalog or default_catalog_lc}"."{database}"."{table.name.lower()}"'
                )
                raise NamespaceSQLScopeError(f"SQL reference is not available in the requested namespace: {rejected}")

        return checked

    @staticmethod
    def requires_namespace_scope_check(sql: str) -> bool:
        """Whether an executor must run :meth:`validate_namespace_sql_scope` on ``sql``.

        True for a dot-qualified table reference, which can override the
        namespace's resolved catalog, and for a relation that names no stored
        table (a table function or pass-through query), which the scope check
        refuses. True as well when the statement does not parse, so the check
        fails closed. Only plain bare-table SQL skips the source lookup.
        """
        try:
            parsed = sqlglot.parse_one(sql, read="trino")
        except (sqlglot.errors.SqlglotError, RecursionError):
            return True
        if parsed is None or _unattributed_relation(parsed) is not None:
            return True
        # Same test as a dot in an ``extract_tables`` entry, on the tree already parsed.
        return any(sum(1 for part in (t.catalog, t.db, t.name) if part) > 1 for t in parsed.find_all(sqlglot.exp.Table))

    @staticmethod
    def referenced_tables(sql: str, dialect: str = "trino") -> list[str]:
        """Bare, lower-cased names of the source tables ``sql`` reads, sorted.

        Reads the statement the way the allowlist check does: CTE references are
        excluded and catalog/schema qualifiers are dropped. It parses with
        ``dialect`` first (Trino, the safety check's default), then with sqlglot's
        default dialect, so Trino-only syntax such as ``CAST(ROW(...) AS ROW(...))``
        still lists its tables. Returns an empty list when neither parse works.
        For reporting only (trace step details) — never use it to authorize, since
        an empty list there would read as "nothing to check".
        """
        if not sql:
            return []
        for read in (dialect, None):
            try:
                refs = SQLFirewall._analyze_refs(sql, dialect=read, log_parse_error=False)
            except Exception:
                # e.g. a TokenError on an unterminated literal, or the parser failing in
                # a way of its own (an ``IndexError`` on some call forms). A trace detail
                # must not fail the request; the firewall's own checks judge such SQL.
                refs = None
            if refs is not None and refs.unattributed_relation is None:
                return sorted(refs.tables)
        # Not the firewall's parse-error event: nothing was authorized here.
        logger.info("referenced_tables_unparsed", sql_len=len(sql))
        return []

    @staticmethod
    def _analyze_refs(sql: str, dialect: str | None = None, *, log_parse_error: bool = True) -> _QueryRefs | None:
        """Parse ``sql`` and extract its table/column references.

        Returns None when the statement cannot be parsed.
        References that bind to a CTE (see ``table_qualifier.resolves_to_cte``)
        are excluded so they are not mistaken for source tables; a qualified or
        out-of-scope reference sharing a CTE's name is still a source table.

        All identifiers are normalized to lower-case so comparisons with the
        grant profile are case-insensitive.

        Args:
            sql: The statement to analyze.
            dialect: sqlglot read-dialect; ``None`` uses sqlglot's default dialect.
                ``evaluate`` does not come through here: it reads the references
                off the statement it already parsed (``_refs_from_ast``).
            log_parse_error: Log ``sql_firewall_parse_error`` when parsing fails.
                ``referenced_tables`` turns it off, since its fallback parse may
                still succeed.
        """
        try:
            parsed = sqlglot.parse_one(sql, read=dialect) if dialect else sqlglot.parse_one(sql)
        except sqlglot.errors.ParseError:
            if log_parse_error:
                # SQL may carry caller-supplied literal values (potential PII); log length only.
                logger.warning("sql_firewall_parse_error", sql_len=len(sql))
            return None
        if parsed is None:
            return None
        return SQLFirewall._refs_from_ast(parsed)

    @staticmethod
    def _refs_from_ast(parsed: sqlglot.exp.Expression) -> _QueryRefs:
        """Extract the table/column references of an already-parsed statement (see :meth:`_analyze_refs`)."""
        unattributed = _unattributed_relation(parsed)
        if unattributed is not None:
            # A table function or pass-through query reads tables it does not
            # name, so its columns cannot be charged to any table (fail closed).
            return _QueryRefs(
                tables=frozenset(),
                columns_by_table={},
                unqualified_columns=frozenset(),
                star_tables=frozenset(),
                bare_star=False,
                unattributed_relation=unattributed,
            )

        # alias/table-name (lowercased) -> every bare table name (lowercased) it
        # names anywhere in the statement. An alias can be reused in another
        # scope (``... FROM customers x UNION ALL ... FROM orders x``), so this is
        # only the fail-closed fallback; references resolve by scope first.
        alias_map: dict[str, set[str]] = {}
        tables: set[str] = set()
        table_refs: set[_TableRef] = set()
        renamed_tables: set[str] = set()
        versioned_tables: set[str] = set()
        for tbl in real_tables(parsed):
            name_lc = tbl.name.lower()
            tables.add(name_lc)
            if tbl.args.get("version") is not None or tbl.args.get("when") is not None:
                versioned_tables.add(name_lc)
            table_alias = tbl.args.get("alias")
            if isinstance(table_alias, sqlglot.exp.TableAlias) and table_alias.columns:
                renamed_tables.add(name_lc)
            table_refs.add(_TableRef(name_lc, tbl.db.lower(), _qualified_reference(tbl.catalog, tbl.db, name_lc)))
            alias_map.setdefault(name_lc, set()).add(name_lc)
            if tbl.alias:
                alias_map.setdefault(tbl.alias.lower(), set()).add(name_lc)
        # ``(customers) AS c(id, s)``: the alias and its column list belong to the
        # parenthesized stored table, not to a derived query.
        for wrapped in parsed.find_all(sqlglot.exp.Subquery):
            wrapped_tables = _parenthesized_tables(wrapped)
            if not wrapped_tables:
                continue
            wrapped_alias = wrapped.args.get("alias")
            if isinstance(wrapped_alias, sqlglot.exp.TableAlias) and wrapped_alias.columns:
                renamed_tables |= wrapped_tables
            if wrapped.alias:
                alias_map.setdefault(wrapped.alias.lower(), set()).update(wrapped_tables)

        def named_tables(binding: _Binding | None, ref: sqlglot.exp.Identifier) -> set[str] | None:
            """Stored tables ``ref`` may denote as a relation name, given its ``binding`` in scope; None when none.

            The binding itself, when it holds on every engine. Otherwise every
            stored table of that name or alias anywhere in the statement is added
            (fail closed). None when there is neither: ``ref`` is then no relation
            the firewall can name (a struct column, a pattern variable), and what is
            read through it is charged to every table.
            """
            if binding is not None and binding.on_every_engine:
                return binding.tables
            elsewhere = alias_map.get(ref.this.lower())
            if binding is None:
                return elsewhere
            return binding.tables | (elsewhere or set())

        # SELECT * exposes every column of the in-scope tables, and so does a star handed
        # to a function: SQL Server's ``CHECKSUM(*)`` hashes every column of the row.
        # ``COUNT(*)`` counts rows and reads none (a qualified ``c.*`` is a Column, below).
        bare_star = any(not _counts_rows(star.parent) for star in parsed.find_all(sqlglot.exp.Star))
        star_tables: set[str] = set()
        columns_by_table: dict[str, set[str]] = {}
        unqualified: set[str] = set()
        whole_row_tables: set[str] = set()
        for col in parsed.find_all(sqlglot.exp.Column):
            star = isinstance(col.this, sqlglot.exp.Star)
            if not star and not col.name:
                continue
            qualifiers = [_identifier(col.args[part]) for part in ("catalog", "db", "table") if col.args.get(part)]
            # What each qualifier is asked for: the next part of the name, and nothing for ``q.*``.
            reads = [*qualifiers[1:], col.this] if qualifiers else []
            bindings = [
                _bind_relation(col, qualifier, None if isinstance(read, sqlglot.exp.Star) else read.name.lower())
                for qualifier, read in zip(qualifiers, reads, strict=True)
            ]
            if not star and not (bindings and bindings[-1] is not None and bindings[-1].on_every_engine):
                # Unqualified, or the qualifier names no relation (a schema, as in public.customers): a name
                # that denotes a stored table is a whole-row reference; a real column of that name fails closed.
                name = _identifier(col.this)
                whole_row_tables |= named_tables(_bind_relation(col, name), name) or set()
            if not qualifiers:
                if star:
                    bare_star = True
                else:
                    unqualified.add(col.name.lower())
                continue
            # ``a.b`` is column ``b`` of relation ``a``, or field ``b`` of column ``a``: the engine reads the
            # second when no relation ``a`` in scope has a column ``b``. That cannot be told without the
            # schema, so the first part of every dotted name is also checked as a column.
            unqualified.add(qualifiers[0].this.lower())
            # Each later part is read through the part before it: ``c.pii.ssn`` is column ``pii`` of
            # relation ``c`` to the engine, and column ``ssn`` of a table ``pii`` to the parser.
            for qualifier, binding, read in zip(qualifiers, bindings, reads, strict=True):
                through = named_tables(binding, qualifier)
                if isinstance(read, sqlglot.exp.Star):
                    if through is None:
                        bare_star = True
                    else:
                        star_tables |= through
                    continue
                read_lc = _identifier(read).this.lower()
                if through is None:
                    unqualified.add(read_lc)
                for table in through or ():
                    columns_by_table.setdefault(table, set()).add(read_lc)

        # ``f(profile -> 'ssn')``: in a function's argument list the parser reads the arrow as a
        # lambda and ``profile`` as its parameter, while PostgreSQL and MySQL read a JSON column
        # there. A parameter name is therefore also checked as an unqualified column, and as a
        # whole-row reference when it is the name of a relation in scope.
        for lam in parsed.find_all(sqlglot.exp.Lambda):
            for parameter in lam.expressions:
                if not isinstance(parameter, sqlglot.exp.Identifier):
                    continue
                unqualified.add(parameter.this.lower())
                whole_row_tables |= named_tables(_bind_relation(lam, parameter), parameter) or set()

        joins = list(parsed.find_all(sqlglot.exp.Join))
        # USING names its columns as bare identifiers, not Column nodes; each is read from both sides.
        unqualified.update(column.name.lower() for join in joins for column in join.args.get("using") or [])

        return _QueryRefs(
            tables=frozenset(tables),
            columns_by_table=columns_by_table,
            unqualified_columns=frozenset(unqualified),
            star_tables=frozenset(star_tables),
            bare_star=bare_star,
            table_refs=frozenset(table_refs),
            whole_row_tables=frozenset(whole_row_tables),
            renamed_tables=frozenset(renamed_tables),
            versioned_tables=frozenset(versioned_tables),
            unnamed_column_read=_unnamed_column_read(parsed, joins),
        )

    @staticmethod
    def extract_tables(sql: str) -> list[str]:
        """Extract table names referenced in a SQL statement via AST parsing.

        Returns a deduplicated list of fully-qualified table names (schema.table
        or just table depending on the SQL).

        Falls back to an empty list if parsing fails — never raises.
        """
        try:
            parsed = sqlglot.parse_one(sql, read="trino")
        except sqlglot.errors.ParseError:
            # SQL may carry caller-supplied literal values (potential PII); log length only.
            logger.warning("sql_firewall_parse_error", sql_len=len(sql))
            return []
        return SQLFirewall._tables_from_ast(parsed)

    @staticmethod
    def _tables_from_ast(parsed: sqlglot.exp.Expression) -> list[str]:
        """Qualified table names of an already-parsed statement (see :meth:`extract_tables`)."""
        tables: list[str] = []
        seen: set[str] = set()
        for table_node in parsed.find_all(sqlglot.exp.Table):
            parts = []
            if table_node.catalog:
                parts.append(table_node.catalog)
            if table_node.db:
                parts.append(table_node.db)
            if table_node.name:
                parts.append(table_node.name)
            if not parts:
                continue
            qualified = ".".join(parts)
            if qualified not in seen:
                seen.add(qualified)
                tables.append(qualified)

        return tables
