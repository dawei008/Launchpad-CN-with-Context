# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Schema visibility for metric reads.

A metric's SQL ``expression`` and ``sourceTable`` disclose table/column names
(``viewSource``), and its ``ontologyConcepts`` disclose ontology IRIs
(``viewOntology``). A schema-blind caller (``data-analyst``) may still list and
read metrics by name, description and AI context, but those fields are withheld.

The rights arrive as ``canViewSource`` / ``canViewOntology`` in the authorizer
context (parsed by :mod:`coa_authorization.schema_visibility`). Only an explicit
non-``"true"`` value withholds. Exception to fail-closed (``missing="full"``): a
request carrying NEITHER flag has no authorizer that sets them in front of it (a
deploy in progress, or dev mode without a roles table), and withholding there
would blank definitions for every caller. A
request carrying only one flag withholds the other.

An ``expression`` is also text a person wrote: it can hold a value of a column the
caller's grant denies, or of a table the grant does not list. So a caller whose
grant on the namespace carries a ``columnDenylist`` or a ``tableAllowlist``
(``columnRestricted``, the flag the sampled-value reads obey) is not given it, on
any read: the name, the description and what the schema rights show stay. Only an
explicit ``"false"`` shows the expression; a request that carries a schema flag
and not this one is treated as restricted. The same exception holds: a request
with none of the three flags has no authorizer in front of it.
"""

from __future__ import annotations

from typing import Any

from coa_authorization.schema_visibility import (
    CAN_VIEW_ONTOLOGY,
    CAN_VIEW_SOURCE,
    COLUMN_RESTRICTED,
    SchemaVisibility,
    column_restricted,
    from_authorizer_context,
)

_FLAGS = (CAN_VIEW_SOURCE, CAN_VIEW_ONTOLOGY, COLUMN_RESTRICTED)


def _authorizer(event: dict[str, Any]) -> dict[str, Any]:
    return (event.get("requestContext") or {}).get("authorizer") or {}


def visibility_from_event(event: dict[str, Any]) -> SchemaVisibility:
    """Read the caller's schema rights from the authorizer context (missing both = full)."""
    return from_authorizer_context(_authorizer(event), missing="full")


def restricted_from_event(event: dict[str, Any]) -> bool:
    """Whether the caller's grant on the namespace restricts tables or columns, so no expression is given.

    Only ``columnRestricted: "false"`` says it does not. A request that carries
    none of the authorizer's flags has no authorizer in front of it (local
    development, an operator's direct invocation) and is not restricted.
    """
    ctx = _authorizer(event)
    if not any(flag in ctx for flag in _FLAGS):
        return False
    return column_restricted(ctx)


def withhold_metric_schema(metric: dict[str, Any], vis: SchemaVisibility, restricted: bool) -> dict[str, Any]:
    """Blank what one serialized metric may not show this caller (returns a new dict).

    ``expression`` and ``sourceTable`` are required by the Smithy output shape,
    so they are emptied rather than dropped. ``restricted`` is
    :func:`restricted_from_event`: the expression goes, the names stay.
    """
    out = dict(metric)
    if restricted and "expression" in out:
        out["expression"] = {"dialects": []}
    if not vis.source:
        if "expression" in out:
            out["expression"] = {"dialects": []}
        if "sourceTable" in out:
            out["sourceTable"] = ""
    if not vis.ontology:
        out.pop("ontologyConcepts", None)
    return out
