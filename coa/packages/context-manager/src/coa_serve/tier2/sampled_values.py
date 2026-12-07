# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Sampled values of a column the caller's grant denies, or of a table it does not list, stay out of the request.

A data source scan samples the values of categorical columns. They reach serve
two ways: in the class text of the ontology index (``context_text``: ``status:text
allowed values: [paid, refunded]``), read by the NL->SQL writer and the SQL
agent's table tools, and as ``distinctValues`` literals of the ontology graph,
read into the T-Box of the SPARQL writers. A writer can copy what its prompt
holds into a string constant of the statement it writes, and so into the answer.

The schema a writer sees is not filtered by the grant (the
firewall enforces tables and columns). Values are data, so they are: before a
prompt is built, the values of every column the grant's ``columnDenylist`` denies
are taken out, and with a ``tableAllowlist`` the values of every table the list
does not name. The table and the column themselves stay.

Fails closed, in these places:

* a class text is read through :func:`class_text` only, and that returns the
  text with values only for a hit that went through :meth:`SampledValues.scope`.
  A new reader that forgets the grant shows no values to anybody;
* which values belong to which column is read from the spans the ingest wrote
  beside the text (``context_value_spans``). A text without usable spans is
  replaced by the text without any values, for every caller with a denied
  column or a table list;
* a span says whether its table and column names are the ones the R2RML maps,
  the names a grant is written in. Values under a name that fell back to an OWL
  label cannot be matched against a grant and are cut for every caller with a
  denied column or a table list;
* a list entry that names a database (``sales_db.orders``) covers a text only if
  the text names that database too: the index does not say which database a bare
  ``orders`` is in;
* the ontology graph says nothing about which table and column a property is:
  the T-Box of a caller with any denied column, or with a table list, holds no
  sampled value at all.

Names are compared as the firewall compares them (``sql_firewall``,
``identifier_rules``): lower-cased, and folded.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

import structlog
from coa_common.constants import SAMPLED_VALUES_MARKER

from ..clients.base import VectorHit
from .identifier_rules import fold_identifier
from .registered_relations import RegisteredRelation, entry_names_view
from .sql_firewall import (
    _bare_table_name,
    _grant_name,
    _grant_table_key,
    _key_covers,
    _name_allowed,
    _normalized_table_allowlist,
    _qualified_reference,
)

logger = structlog.get_logger(__name__)

# What the ingest writes before a column's sampled values (``catalog/ingest.py``).
VALUES_MARKER = SAMPLED_VALUES_MARKER

# Set on a hit whose class text was cut to what the caller's grant allows.
_SCOPED = "sampled_values_scoped"
_TEXT = "context_text"
_SPANS = "context_value_spans"


@dataclass(frozen=True)
class SampledValues:
    """Which sampled column values one caller's request may be given."""

    # ``columnDenylist`` as the firewall reads it: table key -> denied names. ``None``
    # withholds every value (no grant was given, or the denylist is malformed and
    # the firewall denies every query of such a grant).
    _denied: dict[str, frozenset[str]] | None
    # ``tableAllowlist`` as the firewall reads it (`_normalized_table_allowlist`): the
    # tables whose values may be shown. ``None`` when the grant declares no list; an
    # empty one lists no table.
    _listed: frozenset[str] | None = None
    # Every key of the ``columnDenylist`` as the grant writes it, with or without a
    # denied column: the relations the grantor spoke about. Any entry makes the
    # caller a restricted one (the firewall holds it to registered relations, and to
    # the views an entry names).
    _entries: frozenset[str] = frozenset()
    # Tables (lower-cased) that are, or may be, a view, each with the registered
    # views of that name (none for a name nothing registered); ``None`` when nobody said.
    _views: Mapping[str, tuple[RegisteredRelation, ...]] | None = None
    # Asks the registry which of some tables may be a view (`views_among`, bound to
    # the request's executor and namespace by whoever built these values).
    _ask_views: Callable[[set[str]], Awaitable[Mapping[str, tuple[RegisteredRelation, ...]] | None]] | None = field(
        default=None, compare=False
    )

    @classmethod
    def for_grant(
        cls,
        profile: dict[str, Any] | None,
        *,
        views: Callable[[set[str]], Awaitable[Mapping[str, tuple[RegisteredRelation, ...]] | None]] | None = None,
    ) -> SampledValues:
        """The values the grant ``profile`` leaves: all of them when it holds neither restriction.

        ``views`` answers which of some tables may be a view (the registry of the
        request's data domain). Without it every table the grant's column
        restriction has no entry for counts as one, and its values are held back.
        """
        return replace(cls._for_grant(profile), _ask_views=views)

    @classmethod
    def _for_grant(cls, profile: dict[str, Any] | None) -> SampledValues:
        grant = profile or {}
        listed: frozenset[str] | None = None
        raw_list = grant.get("tableAllowlist")
        if raw_list is not None:
            # Read as the firewall reads it, which denies every query of a grant whose list is not one.
            if not isinstance(raw_list, (list, tuple)):
                return cls(None)
            try:
                listed = frozenset(_normalized_table_allowlist(raw_list) or ())
            except TypeError:
                return cls(None)
        raw = grant.get("columnDenylist")
        if raw is None:
            return cls({}, listed)
        if not isinstance(raw, dict):
            return cls(None)
        denied: dict[str, set[str]] = {}
        for table, columns in raw.items():
            if not isinstance(columns, (list, tuple, set, frozenset)):
                return cls(None)
            denied.setdefault(_grant_table_key(table), set()).update(
                name for column in columns for name in (str(column).lower(), _grant_name(column))
            )
        entries = frozenset(str(table) for table in raw)
        return cls({key: frozenset(names) for key, names in denied.items() if names}, listed, entries)

    async def scoped(self, hits: Iterable[VectorHit]) -> list[VectorHit]:
        """:meth:`scope`, after asking the registry which of the tables ``hits`` describe may be a view.

        Only a grant with a column restriction depends on the answer. No registry to
        ask, or one that cannot be read: any of them may be a view.
        """
        hits = list(hits)
        if not self._entries or self._ask_views is None:
            return self.scope(hits)
        names = {_class_table(str(hit.metadata.get(_TEXT) or "") or hit.text) for hit in hits} - {""}
        try:
            views = await self._ask_views(names)
        except Exception:
            views = None
        return replace(self, _views=views).scope(hits)

    def _may_be_a_view(self, table: str) -> bool:
        """Whether ``table`` is a view as far as this request knows: one the registry called a view, or nobody said."""
        return self._views is None or not table or table in self._views

    def _closed_view(self, table: str) -> bool:
        """Whether ``table`` is, or may be, a view the grant's column restriction does not open.

        A view returns columns of other tables under names of its own, and the
        firewall lets a caller with a column restriction read it only when the
        grant has an entry that names it. Its sampled values are held back the
        same way: a column of the view may be a denied column of the table under
        it. Which schema's view a class text describes is not known here, so every
        registered view of that name has to be named by an entry; a name the
        registry knows no view under, and any name when the registry was not
        asked or could not be read, is closed.
        """
        if not self._entries or not self._may_be_a_view(table):
            return False
        registered = (self._views or {}).get(table, ())
        return not registered or not all(
            any(entry_names_view(entry, view) for entry in self._entries) for view in registered
        )

    @classmethod
    def withheld(cls) -> SampledValues:
        """No sampled value at all: what a reader gets that was not told the caller's grant."""
        return cls(None)

    @property
    def unrestricted(self) -> bool:
        """Whether the grant has no column restriction and lists no tables, so every value may be shown.

        An entry that denies no column is a column restriction too: its holder
        reads registered relations only, and of the views those an entry names.
        """
        return self._denied == {} and self._listed is None and not self._entries

    def lists(self, table: str) -> bool:
        """Whether the grant lets the caller read ``table``: no ``tableAllowlist``, or an entry for it.

        Read as :func:`tables_visible_to` reads a name: a bare entry covers the
        table in any database, an entry naming a database only a name that names it.
        A name that holds a dot is matched whole only: the index names a table by
        its own name, so ``archive.orders`` may be one table called that, which the
        firewall does not let a caller with a bare ``orders`` entry read.
        """
        if self._denied is None:
            return False
        if self._listed is None:
            return True
        if "." in table:
            parts = _grant_table_key(table).split(".")
            catalog = parts[-3] if len(parts) >= 3 else ""
            qualified = _qualified_reference(catalog, parts[-2], parts[-1])
            return bool(qualified) and qualified in self._listed
        bare = _bare_table_name(table)
        return bool(bare) and _name_allowed(table, bare, set(self._listed))

    def denies(self, tables: Iterable[str], columns: Iterable[str]) -> bool:
        """Whether a column known by any of ``columns``, of a table known by any of ``tables``, may be a denied one.

        A key naming a database covers the table whatever database it is in: which
        one a class text or a graph class describes is not known here.
        """
        if self._denied is None:
            return True
        names = _table_names(tables)
        written = {str(column).lower() for column in columns} | {_grant_name(column) for column in columns}
        folded = {fold_identifier(name) for name in written}
        for key, denied in self._denied.items():
            if not any(_key_covers(key, name, "") for name in names):
                continue
            if written & denied or folded & {fold_identifier(name) for name in denied}:
                return True
        return False

    def scope(self, hits: Iterable[VectorHit]) -> list[VectorHit]:
        """``hits`` with each class text cut to what the grant allows, marked as readable by :func:`class_text`."""
        return [self._scoped(hit) for hit in hits]

    def _scoped(self, hit: VectorHit) -> VectorHit:
        rich = str(hit.metadata.get(_TEXT) or "")
        if self.unrestricted:
            text = rich or hit.text
        elif self._closed_view(_class_table(rich or hit.text)):
            logger.info("sampled_values_withheld", table=_class_table(rich or hit.text), reason="view_without_entry")
            text = _text_without_values(hit, _class_table(rich or hit.text))
        elif VALUES_MARKER in rich:
            text = self._without_denied_values(hit, rich)
        else:
            text = rich or _text_without_values(hit, _class_table(hit.text))
        return replace(hit, metadata={**hit.metadata, _TEXT: text, _SCOPED: True})

    def _without_denied_values(self, hit: VectorHit, rich: str) -> str:
        table = _class_table(rich)
        spans = _value_spans(hit, rich)
        if self._denied is None or not table or spans is None:
            # Whose values these are cannot be told: the text that never held any.
            logger.info("sampled_values_withheld", table=table, reason="no_spans" if spans is None else "no_grant")
            return _text_without_values(hit, table)
        kept = rich
        withheld = []
        listed = self.lists(table)
        for column, start, end, physical in reversed(spans):
            # A name that is not the mapped one may be any table and any column: one
            # outside the list, or a denied one.
            if not physical or not listed or self.denies([table], [column]):
                kept = kept[:start] + kept[end:]
                withheld.append(column)
        if withheld:
            # Table and column names, as the firewall's own denial log holds them. No value.
            reason = "denied_or_unmapped" if listed else "table_not_listed"
            logger.info("sampled_values_withheld", table=table, columns=sorted(withheld), reason=reason)
        return kept


def class_text(hit: VectorHit) -> str:
    """The text that describes ``hit``'s table to a writer: the one reader of ``context_text``.

    With sampled values only for a hit a :class:`SampledValues` scoped to the
    caller's grant; otherwise the embedded text, which never held a value.
    """
    if hit.metadata.get(_SCOPED) is True:
        return str(hit.metadata.get(_TEXT) or "")
    return _text_without_values(hit, _class_table(hit.text))


def _text_without_values(hit: VectorHit, table: str) -> str:
    """The embedded text of ``hit``, which the ingest writes without values; the bare table should it hold any."""
    if VALUES_MARKER in hit.text:
        return f"Table: {table}" if table else ""
    return hit.text or (f"Table: {table}" if table else "")


def _table_names(tables: Iterable[str]) -> set[str]:
    names: set[str] = set()
    for table in tables:
        lowered = str(table).strip().lower()
        names.update(name for name in (lowered, _bare_table_name(lowered)) if name)
    return names


def _class_table(text: str) -> str:
    """The table a class text describes (``Table: <name> | ...``), or ``""``."""
    if not text.startswith("Table: "):
        return ""
    return text.split(" | ")[0].removeprefix("Table: ").strip().lower()


def _value_spans(hit: VectorHit, rich: str) -> list[tuple[str, int, int, bool]] | None:
    """``(column, start, end, physical)`` of every value block in ``rich``, or None when the spans cannot be trusted.

    Trusted only when each span is a whole ``allowed values: [...]`` block of this
    text and no such block lies outside the spans. Spans written for another text
    (an index document whose two fields were written at different times) fail one
    or the other.
    """
    raw = hit.metadata.get(_SPANS)
    if not raw:
        return None
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return None
    if not isinstance(parsed, list):
        return None
    spans: list[tuple[str, int, int, bool]] = []
    cursor = 0
    rest = []
    for item in parsed:
        if not (isinstance(item, (list, tuple)) and len(item) == 4):
            return None
        column, start, end, physical = item
        if not (isinstance(column, str) and type(start) is int and type(end) is int and type(physical) is bool):
            return None
        if not (cursor <= start < end <= len(rich)):
            return None
        block = rich[start:end]
        if not (block.startswith(VALUES_MARKER) and block.endswith("]")):
            return None
        rest.append(rich[cursor:start])
        spans.append((column, start, end, physical))
        cursor = end
    rest.append(rich[cursor:])
    if VALUES_MARKER in "".join(rest):
        return None
    return spans
