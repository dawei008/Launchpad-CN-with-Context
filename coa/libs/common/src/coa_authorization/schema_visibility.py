# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Shared contract for the schema-visibility authorizer flags.

A caller's right to see
physical source schema (``viewSource``) and ontology schema (``viewOntology``)
is decided by Cedar and forwarded to downstream handlers as string flags in the
API Gateway authorizer context. The control-plane authorizer and the MCP server
produce them; the grant handlers and the metric service consume them.

This module is the single definition of the flag names, the Cedar action names
behind them and the parsing rule, so a producer and a consumer cannot drift
apart. Which response fields each service withholds stays in that service,
since it depends on the service's own response shape.

Every consumer states its missing-flag rule explicitly through ``missing``:

* ``"blind"`` -- an absent flag withholds (fail closed). The default rule.
* ``"full"`` -- if NEITHER flag is present the caller keeps full visibility;
  any flag that is present must still be ``"true"``. This is the deliberate
  metric-read rule for the deploy window in which the metric service is live
  before the authorizer that sets the flags.

Only the string ``"true"`` (case-insensitive) grants; every other value
withholds.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

CAN_VIEW_SOURCE = "canViewSource"
CAN_VIEW_ONTOLOGY = "canViewOntology"
VIEW_SOURCE_NAMESPACES = "viewSourceNamespaces"
# "true" when a grant of the caller on the request's namespace carries a
# ``columnDenylist`` with an entry, or a ``tableAllowlist``. The reads that
# return sampled column values (a table's ``distinctValues``, the ontology's Turtle,
# a property's value literals) leave them out for such a caller, and the metric
# reads leave out a metric's expression, which can hold such a value in the text a
# person wrote: the schema right says the caller may see names, the grant says
# which columns' data, or which tables' data, it may not. The name says columns;
# the flag covers a table allowlist as well.
COLUMN_RESTRICTED = "columnRestricted"

# The predicates of a namespace's graph whose literal is not a name, by local name:
# the values a scan sampled from a column (written by the ontology ingest) and the
# statements a person wrote for a governed metric (written by the metric service as
# a vertex of the same graph). A read that returns the literals of a vertex leaves
# these out for a caller ``COLUMN_RESTRICTED`` speaks of. One list for every such
# read; a writer that adds a predicate holding data, or text a person wrote that
# can quote data, adds it here.
RESTRICTED_GRAPH_PREDICATES = frozenset({"distinctValues", "expressionDialects"})

VIEW_SOURCE_ACTION = "viewSource"
VIEW_ONTOLOGY_ACTION = "viewOntology"

# Wildcard entry in ``viewSourceNamespaces``: the caller holds ``viewSource``
# platform-wide (a global role), so every namespace is visible.
PLATFORM_NAMESPACE = "*"

MissingRule = Literal["full", "blind"]


@dataclass(frozen=True)
class SchemaVisibility:
    """Whether the caller may see source schema and ontology schema."""

    source: bool
    ontology: bool

    @property
    def full(self) -> bool:
        """True when the caller may see both source and ontology schema."""
        return self.source and self.ontology


FULL_VISIBILITY = SchemaVisibility(source=True, ontology=True)
NO_VISIBILITY = SchemaVisibility(source=False, ontology=False)


def _flag(value: bool) -> str:
    return "true" if value else "false"


def _is_true(value: Any) -> bool:
    return isinstance(value, str | bool) and str(value).lower() == "true"


def to_authorizer_flags(vis: SchemaVisibility) -> dict[str, str]:
    """Serialize ``vis`` as authorizer-context flags (string values, as API Gateway requires)."""
    return {CAN_VIEW_SOURCE: _flag(vis.source), CAN_VIEW_ONTOLOGY: _flag(vis.ontology)}


def from_authorizer_context(ctx: Mapping[str, Any] | None, *, missing: MissingRule) -> SchemaVisibility:
    """Parse the flags from an authorizer context under the given missing-flag rule."""
    ctx = ctx or {}
    if missing == "full" and CAN_VIEW_SOURCE not in ctx and CAN_VIEW_ONTOLOGY not in ctx:
        return FULL_VISIBILITY
    return SchemaVisibility(
        source=_is_true(ctx.get(CAN_VIEW_SOURCE)),
        ontology=_is_true(ctx.get(CAN_VIEW_ONTOLOGY)),
    )


def column_restricted(ctx: Mapping[str, Any] | None) -> bool:
    """Whether sampled column values, and metric expressions, are to be withheld from the caller.

    Only an explicit ``"false"`` shows them: a missing or unreadable flag
    withholds (fail closed), as for the grant listings. The authorizer emits the
    flag on every read that can return either.
    """
    value = (ctx or {}).get(COLUMN_RESTRICTED)
    return not (isinstance(value, str | bool) and str(value).lower() == "false")


def is_restricted_graph_predicate(predicate: object, label: object = "") -> bool:
    """Whether an edge of a vertex holds what a restricted caller is not shown (``RESTRICTED_GRAPH_PREDICATES``).

    ``predicate`` is the predicate's IRI and ``label`` the short name a read may
    give beside it. The vocabulary's namespace is not compared: it is a deployment
    setting, and an uploaded ontology may write the same name under another.
    """
    local = str(predicate or "").rsplit("#", 1)[-1].rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    return local in RESTRICTED_GRAPH_PREDICATES or str(label or "") in RESTRICTED_GRAPH_PREDICATES


def restricts_data(grant: Mapping[str, Any] | None) -> bool:
    """Whether a grant makes its holder a restricted caller of the namespace's data.

    ``grant`` is a stored grant item or the merged restrictions of a caller's
    grants (the keys are the same). A declared ``tableAllowlist``, or a
    ``columnDenylist`` with an entry. Any stored list counts, an empty one and
    one that cannot be read included, and so does an entry that denies no column
    (a view named so that its holder may read it): the serve runtime reads a
    grant the same way (``coa_serve.role_resolver``, ``identifier_rules.restricts_data``)
    and holds such a caller to the relations the data domain registered. A
    ``columnDenylist`` without any entry restricts nothing.
    """
    grant = grant or {}
    denylist = grant.get("columnDenylist")
    if grant.get("tableAllowlist") is not None:
        return True
    if denylist is None:
        return False
    # A shape that cannot be read restricts: the firewall denies every statement of such a grant.
    return not isinstance(denylist, Mapping) or len(denylist) > 0


def to_restriction_flag(restricted: bool) -> dict[str, str]:
    """Serialize whether the caller's grants restrict its data as the authorizer-context flag."""
    return {COLUMN_RESTRICTED: _flag(restricted)}


def to_namespace_list(namespace_ids: Iterable[str]) -> str:
    """Serialize the namespaces where the caller holds ``viewSource`` (comma-separated)."""
    return ",".join(ns for ns in namespace_ids if ns)


def from_namespace_list(ctx: Mapping[str, Any] | None) -> frozenset[str]:
    """Namespaces named by ``viewSourceNamespaces``; empty when the key is absent (fail closed)."""
    raw = (ctx or {}).get(VIEW_SOURCE_NAMESPACES)
    if not isinstance(raw, str):
        return frozenset()
    return frozenset(ns.strip() for ns in raw.split(",") if ns.strip())
