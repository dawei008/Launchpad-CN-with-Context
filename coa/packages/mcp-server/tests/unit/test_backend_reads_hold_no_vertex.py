# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The MCP server asks the backend functions for two lists and never for a vertex.

A vertex lookup of the ontology function returns the literals of a vertex, a
metric's statements among them; it cuts them for a restricted caller by the
authorizer's flag. This server invokes that function directly, with a context it
builds itself. It asks for the schema only (names, labels, descriptions), and the
metric function for the list, with ``columnRestricted`` from the caller's grants
(``test_server``). The other four tools go to the serve
runtime, which resolves the caller's grants itself.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from coa_common.constants import DESCRIBE_SCHEMA_RESOURCE, LIST_METRICS_RESOURCE
from coa_mcp.tools import discovery

pytestmark = pytest.mark.unit

SRC = Path(discovery.__file__).resolve().parents[1]


class _Backend:
    def __init__(self, answer: dict) -> None:
        self.answer = answer
        self.asked: list[dict] = []

    async def invoke_api(self, **request) -> dict:
        self.asked.append(request)
        return self.answer


async def test_describe_schema_asks_for_the_schema_and_passes_on_classes_only():
    statement = "SELECT 1 WHERE ssn = 'VAL-7Q2-DENIED'"
    backend = _Backend(
        {
            "classes": [{"uri": "urn:coa:ns:metric:paid", "label": "paid"}],
            "ontologyVersion": "3",
            # Not part of the schema answer: a field of another read is not passed on.
            "edges": [{"predicate_label": "expressionDialects", "neighbor": {"label": statement}}],
        }
    )

    result = await discovery.describe_schema(backend, "ns", "token", authorizer_context={"userId": "u"})

    assert [(r["method"], r["resource"]) for r in backend.asked] == [("GET", DESCRIBE_SCHEMA_RESOURCE)]
    assert result == {"classes": [{"uri": "urn:coa:ns:metric:paid", "label": "paid"}], "ontologyVersion": "3"}


def test_the_backend_functions_are_asked_for_these_two_reads_only():
    """A third read of a backend function is a new way to a vertex: decide what a restricted caller gets there."""
    resources: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "invoke_api":
                resources += [ast.unparse(k.value) for k in node.keywords if k.arg == "resource"]

    assert sorted(resources) == ["DESCRIBE_SCHEMA_RESOURCE", "LIST_METRICS_RESOURCE"]
    assert (LIST_METRICS_RESOURCE, DESCRIBE_SCHEMA_RESOURCE) == (
        "/namespaces/{namespaceId}/metrics",
        "/namespaces/{namespaceId}/schema",
    )
