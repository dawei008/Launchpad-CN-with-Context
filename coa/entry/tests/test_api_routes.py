"""The entry's API route table: same routes as the API stack deploys, matched as API Gateway matches them."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest
from coa_entry.api_routes import ApiRouteTable

ROOT = Path(__file__).resolve().parents[2]
NS = "0b6f5c0e-1111-4222-8333-444455556666"
TABLE = ApiRouteTable.load()


def _generator():
    spec = importlib.util.spec_from_file_location("generate_api_routes", ROOT / "entry/scripts/generate_api_routes.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["generate_api_routes"] = module
    spec.loader.exec_module(module)
    return module


def test_the_shipped_table_is_what_the_openapi_documents_of_the_api_stack_say() -> None:
    """Fails - it does not skip - when the documents are missing: without them nothing proves the table."""
    generator = _generator()
    for document in generator.DOCUMENTS:
        assert document.is_file(), f"{document} is missing: run `make setup` (smithy-generate) first"
    assert generator.TABLE.read_text(encoding="utf-8") == generator.render(
        generator.merged_routes(), generator.routes_with_a_body()
    ), (
        "entry/src/coa_entry/api_routes_table.json differs from the OpenAPI documents: "
        "run entry/scripts/generate_api_routes.py"
    )


def test_the_merge_is_the_api_stacks_merge() -> None:
    """Every path and method of both documents, and nothing else (``mergeOpenApiPaths`` in infra/lib/utils)."""
    generator = _generator()
    expected = set()
    for document in generator.DOCUMENTS:
        for resource, operations in json.loads(document.read_text())["paths"].items():
            expected |= {(method.upper(), resource) for method in operations}
    assert set(TABLE.routes) == expected and len(TABLE.routes) == len(expected) > 150


def test_a_path_and_method_defined_by_both_documents_is_an_error(tmp_path: Path) -> None:
    generator = _generator()
    first, second = tmp_path / "a.json", tmp_path / "b.json"
    first.write_text(json.dumps({"paths": {"/x": {"get": {}, "post": {}}}}))
    second.write_text(json.dumps({"paths": {"/x": {"put": {}}, "/y": {"get": {}}}}))
    assert generator.merged_routes((first, second)) == [["GET", "/x"], ["POST", "/x"], ["PUT", "/x"], ["GET", "/y"]]
    second.write_text(json.dumps({"paths": {"/x": {"post": {}}}}))
    with pytest.raises(SystemExit, match="defined by both"):
        generator.merged_routes((first, second))


@pytest.mark.parametrize(
    ("method", "path", "resource", "parameters"),
    [
        ("GET", "/namespaces", "/namespaces", {}),
        ("GET", f"/namespaces/{NS}", "/namespaces/{namespaceId}", {"namespaceId": NS}),
        ("GET", f"/namespaces/{NS}/metrics", "/namespaces/{namespaceId}/metrics", {"namespaceId": NS}),
        (
            "GET",
            f"/namespaces/{NS}/metrics/gross%20margin%2Fregion%20%28%25%29",
            "/namespaces/{namespaceId}/metrics/{name}",
            {"namespaceId": NS, "name": "gross%20margin%2Fregion%20%28%25%29"},
        ),
        # An ontology IRI is ONE segment with encoded slashes; the value is the raw segment, escapes untouched.
        (
            "GET",
            f"/namespaces/{NS}/ontologies/http%3A%2F%2Fexample.org%2Fo%23X/download",
            "/namespaces/{namespaceId}/ontologies/{ontologyId}/download",
            {"namespaceId": NS, "ontologyId": "http%3A%2F%2Fexample.org%2Fo%23X"},
        ),
        (
            "GET",
            f"/namespaces/{NS}/ontologies/http%3a%2f%2fexample.org%2fo/download",  # lower-case escapes stay
            "/namespaces/{namespaceId}/ontologies/{ontologyId}/download",
            {"namespaceId": NS, "ontologyId": "http%3a%2f%2fexample.org%2fo"},
        ),
        # A literal segment wins over a parameter at the same position.
        ("POST", f"/namespaces/{NS}/ontologies/upload-url", "/namespaces/{namespaceId}/ontologies/upload-url", None),
        ("POST", f"/namespaces/{NS}/proposals/update", "/namespaces/{namespaceId}/proposals/update", None),
        ("GET", f"/namespaces/{NS}/proposals/p-1", "/namespaces/{namespaceId}/proposals/{proposalId}", None),
        ("GET", "/principals/user%3Aalice%40example.com/grants", "/principals/{principalId}/grants", None),
        ("GET", "/health", "/health", {}),
        ("OPTIONS", f"/namespaces/{NS}/metrics", "/namespaces/{namespaceId}/metrics", {"namespaceId": NS}),
    ],
)
def test_a_request_is_matched_to_its_resource_with_raw_path_parameters(
    method: str, path: str, resource: str, parameters: dict[str, str] | None
) -> None:
    route = TABLE.match(method, path)
    assert route is not None and (route.method, route.resource) == (method, resource)
    if parameters is not None:
        assert dict(route.path_parameters) == parameters


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/"),
        ("GET", "/nope"),
        ("GET", "/namespaces/"),  # a trailing slash is another path
        ("GET", f"/namespaces/{NS}/"),
        ("GET", f"/namespaces/{NS}/metrics/a/b"),  # a raw slash splits the segment: no such resource
        ("GET", f"/namespaces/{NS}/ontologies/http:/example.org/o/download"),
        ("HEAD", "/namespaces"),  # the API has no HEAD method anywhere
        ("DELETE", "/namespaces"),
        ("GET", f"/namespaces/{NS}/ontologies/upload-url"),  # the literal resource exists, not with this method
        ("TRACE", "/health"),
        ("GET", "namespaces"),
        ("GET", "/Namespaces"),  # resources are case-sensitive
        ("GET", "/namespaces//metrics"),  # an empty segment is not a parameter value
    ],
)
def test_what_the_api_has_no_route_for_is_not_matched(method: str, path: str) -> None:
    assert TABLE.match(method, path) is None


def test_only_the_health_probe_and_preflights_go_without_the_authorizer() -> None:
    unauthenticated = {
        (r.method, r.resource)
        for r in map(lambda pair: TABLE.match(*_example(pair)), TABLE.routes)
        if r and not r.authenticated
    }  # noqa: C417, E501
    assert ("GET", "/health") in unauthenticated
    assert {method for method, _ in unauthenticated} == {"GET", "OPTIONS"}
    assert [resource for method, resource in unauthenticated if method == "GET"] == ["/health"]
    assert TABLE.match("GET", "/system-health").authenticated  # type: ignore[union-attr]


def _example(route: tuple[str, str]) -> tuple[str, str]:
    """A concrete path for a route: every ``{parameter}`` replaced by a value."""
    method, resource = route
    return method, "/".join("v" if part.startswith("{") else part for part in resource.split("/"))


def test_every_route_of_the_table_matches_itself() -> None:
    for method, resource in TABLE.routes:
        route = TABLE.match(*_example((method, resource)))
        assert route is not None and (route.method, route.resource) == (method, resource), (method, resource)


def test_the_matcher_refuses_a_table_it_cannot_match_like_api_gateway() -> None:
    with pytest.raises(ValueError, match="greedy"):
        ApiRouteTable([("GET", "/files/{proxy+}")])
    with pytest.raises(ValueError, match="two parameter names"):
        ApiRouteTable([("GET", "/a/{x}/b"), ("GET", "/a/{y}/c")])
