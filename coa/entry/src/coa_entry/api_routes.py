"""Which API resource a request belongs to (docs/cn/interfaces/api-auth.md, section 3 step 1).

With IAM-authenticated API methods the entry asks the authorizer itself, and the authorizer decides on the API
*resource template* and the path parameters, not on the raw path. So the entry must find, for a method and a path,
the same resource API Gateway will dispatch to. The integration Lambdas compare the two (the wrapper's
``route_mismatch``), so a difference fails closed.

Rules, as in API Gateway: a path matches a template when they have the same number of segments and every literal
segment is equal; where both a literal and a ``{parameter}`` segment could take a segment, the literal wins. A
parameter's value is the raw segment exactly as the client sent it: not decoded, not re-encoded, the case of its
percent-escapes untouched - an ontology IRI is one segment with encoded slashes.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

_TABLE_FILE = Path(__file__).with_name("api_routes_table.json")

# Answered by API Gateway itself (mock integrations): no Lambda, no authorizer, none of the entry's two headers.
_UNAUTHENTICATED = frozenset({("GET", "/health")})
_UNAUTHENTICATED_METHODS = frozenset({"OPTIONS"})
# Methods that carry a body only if the API model gives their operation one. (POST, PUT and PATCH may carry
# one in any case: clients send an empty JSON object to operations that take no input.)
_BODY_ONLY_IF_MODELLED = frozenset({"GET", "HEAD", "DELETE"})


@dataclass(frozen=True, slots=True)
class ApiRoute:
    """A matched route: what the authorizer is asked about and what the envelope tells the wrapper."""

    method: str
    resource: str
    path_parameters: Mapping[str, str]
    # Whether a request on this route may carry a body at all.
    takes_body: bool = True

    @property
    def authenticated(self) -> bool:
        """Whether the route is Lambda-backed, i.e. needs the authorizer and the two headers."""
        return self.method not in _UNAUTHENTICATED_METHODS and (self.method, self.resource) not in _UNAUTHENTICATED


@dataclass(slots=True)
class _Node:
    literals: dict[str, _Node] = field(default_factory=dict)
    parameter: tuple[str, _Node] | None = None
    resource: str | None = None
    methods: set[str] = field(default_factory=set)


class ApiRouteTable:
    """The API's routes, matched as API Gateway matches them."""

    def __init__(self, routes: list[tuple[str, str]], bodies: list[tuple[str, str]] | None = None) -> None:
        """Build the table from ``(METHOD, resource template)`` pairs; ``bodies``: those with a request body."""
        self._root = _Node()
        self._bodies = frozenset((method.upper(), resource) for method, resource in bodies or ())
        self.routes = tuple(sorted(set(routes), key=lambda route: (route[1], route[0])))
        for method, resource in self.routes:
            node = self._root
            for segment in _segments(resource):
                if segment.startswith("{") and segment.endswith("}"):
                    name = segment[1:-1]
                    if name.endswith("+"):
                        raise ValueError(f"greedy path parameter in {resource!r}: not supported by this matcher")
                    if node.parameter is None:
                        node.parameter = (name, _Node())
                    elif node.parameter[0] != name:
                        raise ValueError(f"two parameter names at one position: {resource!r}")
                    node = node.parameter[1]
                else:
                    node = node.literals.setdefault(segment, _Node())
            node.resource = resource
            node.methods.add(method.upper())

    @classmethod
    def load(cls, path: Path = _TABLE_FILE) -> ApiRouteTable:
        """The table shipped with the entry."""
        table = json.loads(path.read_text(encoding="utf-8"))
        return cls(
            [(method, resource) for method, resource in table["routes"]],
            [(method, resource) for method, resource in table["bodies"]],
        )

    def match(self, method: str, raw_path: str) -> ApiRoute | None:
        """The route of ``method`` and ``raw_path`` (the path after ``/api``, no query string), or ``None``."""
        if not raw_path.startswith("/"):
            return None
        found = self._find(self._root, _segments(raw_path), 0, {})
        if found is None:
            return None
        node, parameters = found
        if node.resource is None or method.upper() not in node.methods:
            return None
        method = method.upper()
        takes_body = method not in _BODY_ONLY_IF_MODELLED or (method, node.resource) in self._bodies
        return ApiRoute(method, node.resource, MappingProxyType(parameters), takes_body)

    def _find(
        self, node: _Node, segments: list[str], index: int, parameters: dict[str, str]
    ) -> tuple[_Node, dict[str, str]] | None:
        if index == len(segments):
            return (node, parameters) if node.resource is not None else None
        segment = segments[index]
        literal = node.literals.get(segment)
        if literal is not None:
            found = self._find(literal, segments, index + 1, parameters)
            if found is not None:
                return found
        if node.parameter is not None and segment != "":
            name, child = node.parameter
            return self._find(child, segments, index + 1, {**parameters, name: segment})
        return None


def _segments(path: str) -> list[str]:
    """Segments of a path that starts with ``/``; the root path has none."""
    return [] if path == "/" else path[1:].split("/")
