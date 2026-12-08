# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A caller with a table or column restriction reads only relations the data domain registered and approved.

A grant's ``columnDenylist`` and ``tableAllowlist`` name relations. The engine
holds more relations than the data domain ever scanned: a view over a restricted
table, a copy of it, a table in a schema beside it. A view that returns ``ssn`` as
``tax_code`` is another relation with another column, and no entry of the grant
names it. So for such a caller every relation a statement names must be one a
steward approved in the data domain's sources (``clients/relation_catalog.py``
reads them from the metadata store); the grant's entries are then matched against
names that mean what the data domain knows them to mean.

The firewall decides from the text, the engine decides which relation the text
names. A reference is matched to a registered relation only where no engine served
here can read it as another one:

* a quoted name must be the registered name, character for character;
* an unquoted name is lower-cased by Trino and PostgreSQL, so it matches a
  registered name that is its lower-case form (and no unquoted name reaches a
  registered name that holds a capital). Where an engine compares by collation
  (``identifier_rules.IdentifierComparison``), or folds nothing, only the
  registered name itself, written in lower case, matches;
* a name that holds a dot, or is longer than an engine keeps, is not matched;
* a reference that names a catalog must name the catalog of the source that
  registered the relation;
* a reference without a catalog resolves in the catalog of the source the
  statement runs on, and one without a schema in a schema of that source's search
  path. It is accepted when the relation is registered wherever it can resolve,
  and refused otherwise: nothing here can tell that no second relation of that
  name exists.

A registered view is a relation of its own, judged by its own column names. Which
columns of which table it returns is not known here, so a caller with a
``columnDenylist`` reads a registered view only when the grant has an entry that
names that view (``sql_firewall``, :func:`entry_names_view`): ``schema.view`` as
the view is registered, character for character. An entry is read widely where it
denies (a bare name denies on every table of that name) and narrowly where it
opens: an entry written for a table must not open a view that shares its name.

Fails closed: a caller that passes no :class:`RegisteredRelations`, a registry
that cannot be read in full, a relation whose approval cannot be read.
"""

from __future__ import annotations

import inspect
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

import sqlglot
import sqlglot.errors
import sqlglot.expressions as exp
import structlog

from ..exceptions import AmbiguousReferenceError
from .identifier_rules import IdentifierComparison, identifier_comparison_for, restricts_data, too_long_to_compare
from .table_qualifier import real_tables

logger = structlog.get_logger(__name__)

# The inducer's token for a schema two sources share (``public__1a2b3c4d``), which
# ``restore_source_schemas`` puts back to the real schema after authorization.
_LOGICAL_SCHEMA = re.compile(r"(.+)__[0-9a-f]{8}")

# A source id that names no source ("" and the executor's placeholder).
_NO_SOURCE = frozenset({"", "default"})

_UNKNOWN_REASON = (
    "Access denied: the tables registered in the data domain could not be read, "
    "so a grant with a table or column restriction cannot be checked"
)


@dataclass(frozen=True)
class RegisteredRelation:
    """One relation a steward approved in a source of the data domain."""

    source_id: str
    # The Athena catalog the source's tables live in, lower-cased.
    catalog: str
    # Schema and name as the scan read them from the engine.
    database: str
    table: str
    # Where a ``schema.table`` name of this source resolves: one space for every Glue
    # database of the root catalog, and one of its own for any other source.
    space: str = ""
    # A view or a materialized view: it returns columns of other relations.
    is_view: bool = False
    # A directly connected database: the engine itself reads the statement. Any other
    # source is read through Athena, which lower-cases every name, quoted too.
    direct: bool = False

    @property
    def lower_case(self) -> bool:
        """Whether Athena, which lower-cases every name, still reads this relation and no twin of it."""
        return self.table == self.table.lower() and self.database == self.database.lower()

    @property
    def schema_key(self) -> str:
        """The schema as a search path names it: as scanned, except in Glue, which lower-cases every name."""
        return self.database if self.space.startswith("source:") else self.database.lower()


@dataclass(frozen=True)
class RegisteredRelations:
    """What the data domain registered of the names one statement reads.

    Holds the approved relations whose name is one the statement names, not the
    whole registry: a reference to anything else finds nothing and is refused.
    """

    relations: frozenset[RegisteredRelation] = frozenset()
    # source id -> every schema a name without a schema may resolve in, spelled as
    # `RegisteredRelation.schema_key` spells a registered one.
    schemas: Mapping[str, frozenset[str]] = field(default_factory=dict)
    # source id -> the space its ``schema.table`` names resolve in (see `RegisteredRelation.space`).
    spaces: Mapping[str, str] = field(default_factory=dict)
    # The source the statement will run on, when the caller hands one to the executor.
    source_id: str = ""
    # Set when the registry could not be read: every reference is refused.
    unreadable: bool = False

    @classmethod
    def unknown(cls) -> RegisteredRelations:
        """The registry could not be read: no reference of a restricted caller is accepted."""
        return cls(unreadable=True)

    def for_source(self, data_source_id: str | None) -> RegisteredRelations:
        """These relations, for a statement the caller will run on ``data_source_id``."""
        source = str(data_source_id or "").removeprefix("DS#")
        return replace(self, source_id="" if source in _NO_SOURCE else source)

    def match(
        self, table: exp.Table, comparison: IdentifierComparison
    ) -> tuple[str | None, tuple[RegisteredRelation, ...]]:
        """The denial reason for the reference ``table``, or the registered relations it may read.

        ``comparison`` is the rule of the engines the statement can reach, as for
        the column restriction.
        """
        if self.unreadable:
            return _UNKNOWN_REASON, ()
        catalog, database, name = table.args.get("catalog"), table.args.get("db"), table.this
        parts = [part for part in (catalog, database, name) if part is not None]
        label = _label(parts)
        if not isinstance(name, exp.Identifier) or not all(isinstance(part, exp.Identifier) for part in parts):
            return f"Access denied: a table reference cannot be matched with the registered tables: {label}", ()
        if any("." in part.this or too_long_to_compare(part.this) for part in parts):
            return f"Access denied: a table reference cannot be matched with the registered tables: {label}", ()

        found = [r for r in self.relations if _names(name, r.table, comparison)]
        if database is not None:
            # A logical token stands for a schema only when no source has a schema of that very name.
            is_a_schema = any(
                database.this.lower() == schema.lower() for schemas in self.schemas.values() for schema in schemas
            )
            found = [r for r in found if _names_schema(database, r.database, comparison, logical=not is_a_schema)]
        if catalog is not None:
            # Athena compares catalog names without case; nothing else is taken for equal.
            found = [r for r in found if r.catalog and catalog.this.lower() == r.catalog]
        # A name with a catalog is read by Athena, and so is every name of a source that
        # is not directly connected. Athena lower-cases ``"Orders"`` and reads ``orders``:
        # a relation registered with a capital is not what such a statement reads.
        found = [r for r in found if r.lower_case or (r.direct and catalog is None)]
        if not found:
            return f"Access denied: not a registered and approved table of the data domain: {label}", ()
        if catalog is not None:
            return None, tuple(found)

        unregistered = f"Access denied: not a registered and approved table of the data source it runs on: {label}"
        if self.source_id and self.source_id not in self.spaces:
            return f"Access denied: the statement's data source is not one of the data domain: {label}", ()
        if database is None:
            # The engine looks the name up in the schemas of the source the statement runs on.
            sources = {self.source_id} if self.source_id else {r.source_id for r in found}
            for source in sources:
                # Spelled as the engine holds them: ``Sales`` and ``sales`` are two schemas
                # on PostgreSQL, and an unquoted search path reaches only the second.
                here = {r.schema_key for r in found if r.source_id == source}
                may_resolve_in = self.schemas.get(source, frozenset())
                if not here:
                    return unregistered, ()
                if not may_resolve_in or not may_resolve_in <= here:
                    return (
                        f"Access denied: '{label}' is not registered in every schema it can resolve in; "
                        "name the schema it is registered in",
                        (),
                    )
            return None, tuple(r for r in found if r.source_id in sources)
        # ``schema.table`` resolves where the source the statement runs on looks schemas up: the
        # source the caller named, else any source of the data domain that has such a schema.
        if self.source_id:
            spaces = {self.spaces[self.source_id]}
        else:
            named = {database.this.lower()}
            token = None if is_a_schema else _LOGICAL_SCHEMA.fullmatch(database.this)
            if token is not None:
                named.add(token.group(1).lower())
            spaces = {
                self.spaces[s]
                for s, schemas in self.schemas.items()
                if s in self.spaces and named & {schema.lower() for schema in schemas}
            }
        for running in spaces:
            if not any(r.space == running for r in found):
                if self.source_id:
                    return unregistered, ()
                return (
                    f"Access denied: '{label}' can resolve in a data source that did not register it; name its catalog",
                    (),
                )
        return None, tuple(r for r in found if r.space in spaces) or tuple(found)


def entry_names_view(entry: Any, view: RegisteredRelation) -> bool:
    """Whether the ``columnDenylist`` key ``entry``, as it is written in the grant, names the registered view ``view``.

    ``schema.view`` exactly as the scan registered them, or that with the catalog
    of the view's source in front (compared without case, as Athena compares a
    catalog). Nothing else: not the bare name (a view of that name in another
    schema, or an entry written for a table of that name, is something else), not
    another case, quoting or spelling, not a schema that merely begins like it. An
    entry without a catalog names the view of that schema and name in every source
    of the data domain that registered one.
    """
    if not isinstance(entry, str) or not view.is_view:
        return False
    name = f"{view.database}.{view.table}"
    if entry == name:
        return True
    return bool(view.catalog) and entry.endswith(f".{name}") and entry[: -len(name) - 1].lower() == view.catalog


def _label(parts: list[Any]) -> str:
    """The reference as written, for a denial reason: the caller's own text, cut short."""
    return ".".join(str(getattr(part, "this", part)) for part in parts)[:200]


def _ascii_lower(text: str) -> str:
    """``text`` with the capitals A-Z lower-cased: what PostgreSQL does to an unquoted name."""
    return "".join(chr(ord(ch) + 32) if "A" <= ch <= "Z" else ch for ch in text)


def _names(identifier: exp.Identifier, registered: str, comparison: IdentifierComparison) -> bool:
    """Whether ``identifier`` can only be read as the registered name ``registered``."""
    written = identifier.this
    if not isinstance(written, str) or not registered:
        return False
    if identifier.args.get("quoted"):
        return written == registered
    lowered = written.lower()
    if comparison is IdentifierComparison.BY_CASE:
        # Trino lower-cases the whole name, PostgreSQL its ASCII capitals: both must give the registered name.
        return lowered == registered and lowered == _ascii_lower(written)
    return written == registered and lowered == written


def _names_schema(
    identifier: exp.Identifier, registered: str, comparison: IdentifierComparison, *, logical: bool = True
) -> bool:
    """`_names` for a schema, which a VKG statement may name by its logical token (when ``logical``)."""
    if _names(identifier, registered, comparison):
        return True
    token = _LOGICAL_SCHEMA.fullmatch(identifier.this) if logical and isinstance(identifier.this, str) else None
    if token is None:
        return False
    real = exp.Identifier(this=token.group(1), quoted=bool(identifier.args.get("quoted")))
    return _names(real, registered, comparison)


def referenced_names(sql: str, dialect: str = "trino") -> frozenset[str]:
    """Lower-cased names of the stored relations ``sql`` names, for the registry to look up.

    Only what to ask the registry for: the firewall matches every reference of the
    statement it parsed itself, and one that is missing here finds nothing there.
    """
    try:
        parsed = sqlglot.parse_one(sql, read=dialect)
    except (sqlglot.errors.SqlglotError, RecursionError):
        return frozenset()
    if parsed is None:
        return frozenset()
    return frozenset(table.name.lower() for table in real_tables(parsed) if table.name)


async def registered_relations_for(
    executor: Any,
    namespace: str,
    profile: dict[str, Any] | None,
    sql: str,
    *,
    data_source_id: str = "",
    dialect: str = "trino",
    tree: exp.Expression | None = None,
) -> RegisteredRelations | None:
    """The registered relations among those ``sql`` names: what a caller passes to ``SQLFirewall.evaluate``.

    Asked only for a grant with a table or column restriction (nothing else is
    judged by it, and nothing is read): ``None`` otherwise. ``data_source_id`` is
    the source the caller will hand the executor with the statement, when it
    already knows one, ``dialect`` the one ``sql`` is read in; with ``tree`` the
    names are taken from that tree and ``sql`` is not read. An executor that
    cannot say, or fails to, gets the answer "unknown", which refuses every reference.
    """
    if not restricts_data(profile):
        return None
    ask = getattr(executor, "registered_relations", None)
    if not callable(ask):
        return RegisteredRelations.unknown()
    try:
        names = (
            referenced_names(sql, dialect)
            if tree is None
            else frozenset(table.name.lower() for table in real_tables(tree) if table.name)
        )
        relations = ask(namespace, names)
        if inspect.isawaitable(relations):
            relations = await relations
    except Exception as exc:
        logger.warning("registered_relations_unreadable", namespace=namespace, error=type(exc).__name__)
        return RegisteredRelations.unknown()
    if not isinstance(relations, RegisteredRelations):
        return RegisteredRelations.unknown()
    return relations.for_source(data_source_id)


async def named_in_registered_schema(
    executor: Any,
    namespace: str,
    sql: str,
    *,
    profile: dict[str, Any] | None = None,
    data_source_id: str = "",
    names: Iterable[str] | None = None,
) -> str:
    """``sql`` as it is handed to the firewall: each name without a schema given the schema it is registered in.

    Where the engine the statement runs on would not find the name otherwise (the
    direct route to MySQL or SQL Server), or would take the first relation of that
    name among several schemas (PostgreSQL, Redshift, a source with a catalog of
    its own, with more than one schema): ``CompositeQueryExecutor.schema_named``.
    Any other statement comes back unchanged. Every path that runs a
    statement calls this first and has the firewall judge what it returns, so the
    text that is authorized is the text that goes on to the executor.

    ``names``: for a statement that spans sources, the bare names the retrieval
    placed in ``data_source_id``; only those are given a schema (see ``schema_named``).

    ``profile``: the grant the firewall will judge the statement by. For one that
    restricts tables or columns, a statement with a name that the step would
    refuse as read two ways comes back as it came, and the firewall refuses it
    (403) whether the name is a registered table or not (see ``schema_named``).

    An executor that cannot do it, or fails, leaves the statement as written.

    Raises:
        AmbiguousReferenceError: A name is registered in more than one schema of the source,
            or cannot be given one where the engine would pick among several.
    """
    ask = getattr(executor, "schema_named", None)
    if not callable(ask):
        return sql
    try:
        placed: dict[str, Any] = {} if names is None else {"names": frozenset(names)}
        if restricts_data(profile):
            placed["restricted"] = True
        named = ask(sql, namespace=namespace, data_source_id=data_source_id, **placed)
        if inspect.isawaitable(named):
            named = await named
    except AmbiguousReferenceError:
        raise
    except Exception as exc:
        logger.warning("schema_named_failed", namespace=namespace, error=type(exc).__name__)
        return sql
    return named if isinstance(named, str) and named else sql


async def refusal_at_run(
    executor: Any,
    namespace: str,
    profile: dict[str, Any] | None,
    sql: str,
    *,
    data_source_id: str = "",
    dialect: str = "trino",
) -> str | None:
    """Why ``sql`` must not be handed to the executor with ``data_source_id``, for a restricted caller; else None.

    The last word before a statement runs, on the text and the source the
    executor is about to get. The firewall judged the statement as it was
    written; on the way here a path may have given its references a catalog and a
    schema (cross-source qualification, a logical schema put back), or chosen the
    source to run it on. Every relation the final text names must be a registered
    one where it will resolve: a name with a catalog in that catalog, any other
    name in the source the executor is handed. ``None`` for a caller without a
    restriction, for whom nothing is read.
    """
    if not restricts_data(profile):
        return None
    relations = await registered_relations_for(executor, namespace, profile, sql, data_source_id=data_source_id)
    comparison = await identifier_comparison_for(executor, namespace, profile)
    if relations is None or comparison is None:
        return _UNKNOWN_REASON
    try:
        parsed = sqlglot.parse_one(sql, read=dialect)
    except (sqlglot.errors.SqlglotError, RecursionError):
        parsed = None
    if parsed is None:
        return "Access denied: the statement to run could not be read for its tables"
    for table in real_tables(parsed):
        reason, _ = relations.match(table, comparison)
        if reason is not None:
            logger.warning("registered_relations_refused_at_run", table=table.name.lower()[:200])
            return reason
    return None


async def views_among(
    executor: Any, namespace: str, names: Iterable[str]
) -> dict[str, tuple[RegisteredRelation, ...]] | None:
    """Which of the tables ``names`` (lower-cased) may be a view, each with the registered views of that name.

    A name is listed when a view is registered under it, or when nothing is
    registered under it at all (it may be a view the data domain never scanned:
    listed without a relation, so that no entry of a grant can name it). For the
    sampled values a caller with a column restriction is shown: a view returns
    columns of other tables under names of its own. ``None`` when the registry
    cannot be read, which the reader treats as "any of them, and none that an
    entry names".
    """
    wanted = frozenset(str(name).lower() for name in names if name)
    ask = getattr(executor, "registered_relations", None)
    if not callable(ask):
        return None
    try:
        relations = ask(namespace, wanted)
        if inspect.isawaitable(relations):
            relations = await relations
    except Exception as exc:
        logger.warning("registered_relations_unreadable", namespace=namespace, error=type(exc).__name__)
        return None
    if not isinstance(relations, RegisteredRelations) or relations.unreadable:
        return None
    tables = {r.table.lower() for r in relations.relations if not r.is_view}
    views: dict[str, list[RegisteredRelation]] = {name: [] for name in wanted - tables}
    for relation in relations.relations:
        if relation.is_view:
            views.setdefault(relation.table.lower(), []).append(relation)
    return {name: tuple(found) for name, found in views.items()}
