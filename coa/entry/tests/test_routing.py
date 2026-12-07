import json
from pathlib import Path

import pytest
from coa_entry.routing import Target, classify


@pytest.mark.parametrize(
    ("target", "expected", "upstream"),
    [
        ("/healthz", Target.HEALTH, ""),
        ("/", Target.NOTICE, ""),
        ("/index.html", Target.NOTICE, ""),
        ("/?utm=x", Target.NOTICE, ""),
        ("/downloads/coa-mcp-proxy-src.zip", Target.PUBLIC_FILE, ""),
        ("/downloads/coa-mcp-proxy-src.zip.sha256", Target.PUBLIC_FILE, ""),
        ("/downloads/coa-entry-ca.pem", Target.PUBLIC_FILE, ""),
        ("/questions/ns-1.json", Target.PUBLIC_FILE, ""),
        ("/runtime-config.json", Target.PUBLIC_FILE, ""),
        ("/runtime-config.json?v=2", Target.PUBLIC_FILE, ""),
        ("/api/namespaces?limit=5", Target.API, "/namespaces?limit=5"),
        ("/api/sources/DS%23abc", Target.API, "/sources/DS%23abc"),
        ("/api/", Target.API, "/"),
        (
            "/idp/realms/platform/.well-known/openid-configuration",
            Target.IDP,
            "/idp/realms/platform/.well-known/openid-configuration",
        ),
        (
            "/idp/realms/platform/protocol/openid-connect/auth?client_id=coa-web",
            Target.IDP,
            "/idp/realms/platform/protocol/openid-connect/auth?client_id=coa-web",
        ),
        (
            "/idp/resources/abc12/login/keycloak.v2/css/styles.css",
            Target.IDP,
            "/idp/resources/abc12/login/keycloak.v2/css/styles.css",
        ),
        ("/agentcore/serve/", Target.AGENTCORE_SERVE, ""),
        ("/agentcore/serve/invocations", Target.AGENTCORE_SERVE, ""),
        ("/agentcore/serve/?qualifier=OTHER", Target.AGENTCORE_SERVE, ""),
        ("/agentcore/mcp/", Target.AGENTCORE_MCP, ""),
        ("/agentcore/mcp/invocations", Target.AGENTCORE_MCP, ""),
    ],
)
def test_routes(target: str, expected: Target, upstream: str) -> None:
    route = classify(target)
    assert route.target is expected
    assert route.upstream_target == upstream


@pytest.mark.parametrize(
    "target",
    [
        # Everything under /idp except the realm and its resources, including the admin console and API.
        "/idp",
        "/idp/",
        "/idp/admin/",
        "/idp/admin/master/console/",
        "/idp/admin/realms/platform/users",
        "/idp/realms/master/protocol/openid-connect/token",
        "/idp/realms/platform",  # no trailing slash: not the allowed prefix
        "/idp/realms/platform-evil/x",
        "/idp/realms/",
        "/idp/health/ready",
        "/idp/metrics",
        "/idp/js/keycloak.js",
        "/idp//admin/",
        "/idp./admin/",
        "/idp/admin./",
        "/idp/realms/platform./x",
        "/idp/realms./platform/",
        "/idp/Realms/platform/",
        "/idp/realms/COA/",
        "/idp/RESOURCES/x",
        "/idp/resources",
        "/idp/realms/platform%20/",
        # Case and encoding variants must not fall through to the static site.
        "/IDP/admin/",
        "/Idp/realms/platform/",
        "/idp%2Fadmin/",
        "/%69dp/admin/",
        "/api",
        "/API/namespaces",
        "/agentcore",
        "/agentcore/",
        "/agentcore/serve",
        "/agentcore/serve/other",
        "/agentcore/serve/invocations/extra",
        "/agentcore/other/",
        "/agentcore/runtimes/arn%3Aaws%3Abedrock-agentcore/invocations",
        "/AgentCore/serve/",
    ],
)
def test_reserved_prefixes_without_a_route_are_not_found(target: str) -> None:
    assert classify(target).target is Target.NOT_FOUND


@pytest.mark.parametrize(
    "target",
    [
        "/idp/realms/platform/../../admin/",
        "/idp/realms/platform/%2e%2e/%2e%2e/admin/",
        "/idp/realms/platform/.%2E/admin/",
        "/idp/realms/platform/..;/..;/admin/",
        "/idp/realms/platform/..%2f..%2fadmin/",
        "/idp/realms/platform/%2e%2e%2fadmin",
        "/idp/realms/platform/%252e%252e/admin/",
        "/idp/realms/platform//admin/",
        "/idp/realms/platform/..\\..\\admin",
        "/idp/realms/platform/account\\x",  # a backslash on its own, no dot segment
        "/api/x\\y",
        "/assets\\x",
        "/idp/realms/platform/%5c..%5cadmin",
        "/idp/resources/../admin/",
        "/api/../idp/admin/",
        "/api/namespaces%2f..%2f..%2fidp",
        "/api/x%5cy",
        "/idp/realms/platform/;x=/../../admin",
        "/idp/realms/platform/protocol;x=1/openid-connect/certs",  # a path parameter, raw...
        "/idp/realms/platform/protocol%3Bx=1/openid-connect/certs",  # ...and percent-encoded
        "/idp/realms/platform/protocol%3bx/openid-connect/certs",
        "/idp/resources/abc%3B/login.css",
        "/idp/realms/platform/%c0%ae%c0%ae/admin/",  # overlong UTF-8 for ".."
        "/idp/realms/platform/..%c0%afadmin",  # overlong UTF-8 for "/"
        "/idp/realms/platform/%e0%80%ae/admin",
        "/idp/realms/platform/../master/",
        "/idp/realms/platform/..%2fmaster",
        "/idp/realms/platform/%2e%2e/admin",
        "/idp/realms/platform/%2E%2E%5Cadmin",
        "/idp/realms/platform/x%00",
        "/idp/realms/platform/x%0a",
        "/api/x/./y",
        "/api//x",
        "/agentcore/serve/../mcp/",
        "/static/../idp/admin/",
        "/a/%00",
        "/a b",
        "/a%0d%0aX-Injected: 1",
        "/a%zz",
        "/a%ff",
        "relative/path",
        "http://evil.example/idp/admin/",
        "/x#fragment",
        "*",
    ],
)
def test_ambiguous_targets_are_refused(target: str) -> None:
    assert classify(target).target is Target.BAD_REQUEST


@pytest.mark.parametrize(
    "target",
    [
        # Routes of a single-page application's pages, and what such an application needs.
        "/namespaces",
        "/namespaces/abc",
        "/playground",
        "/authenticate/?code=x&state=y",
        "/assets/index-abc123.js",
        "/favicon.svg",
        "/index.htm",
        "/index.html/",
        "/INDEX.HTML",
        # Not the literal prefixes of the public files.
        "/downloads",
        "/questions",
        "/Downloads/coa-mcp-proxy-src.zip",
        "/downloads./x",
        "/runtime-config.json/",
        "/runtime-config.json/x",
        "/Runtime-Config.json",
        "/runtime-config.jsonx",
        # Look-alikes of reserved prefixes.
        "/api-keys",
        "/idpx/realms/platform/",
    ],
)
def test_no_other_path_leads_anywhere(target: str) -> None:
    """The entry has no web application: no page route, no asset and no fallback to a page."""
    assert classify(target).target is Target.NOT_FOUND


def test_query_string_does_not_influence_the_route() -> None:
    assert classify("/x?next=/idp/admin/").target is Target.NOT_FOUND
    assert classify("/?next=/idp/admin/").target is Target.NOTICE
    assert classify("/idp/admin/?x=/idp/realms/platform/").target is Target.NOT_FOUND
    # An encoded slash in a query is data, not path.
    route = classify(
        "/idp/realms/platform/protocol/openid-connect/auth?redirect_uri=https%3A%2F%2Fh%3A8443%2Fauthenticate%2F"
    )
    assert route.target is Target.IDP
    assert route.upstream_target.endswith("?redirect_uri=https%3A%2F%2Fh%3A8443%2Fauthenticate%2F")


WEB_APP_PATHS = sorted(
    {entry["path"] for entry in json.loads((Path(__file__).parent / "data" / "webapp_api_paths.json").read_text())}
)


def test_the_recorded_web_app_paths_are_there() -> None:
    # Produced by launchpad/frontend/src/coa/services/api-path-encoding.contract.test.ts from the app's own request
    # construction; that test fails if the app stops producing exactly these.
    assert len(WEB_APP_PATHS) >= 12
    assert any("%2F" in path for path in WEB_APP_PATHS) and any("%2520" in path for path in WEB_APP_PATHS)
    assert any("%3B" in path for path in WEB_APP_PATHS) and any("%40" in path for path in WEB_APP_PATHS)


@pytest.mark.parametrize("path", WEB_APP_PATHS)
def test_api_paths_the_web_app_sends_are_forwarded_byte_for_byte(path: str) -> None:
    for target in (path, path + "?limit=5&q=a%2Fb"):
        route = classify(target)
        assert route.target is Target.API
        assert route.upstream_target == target[len("/api") :]  # nothing decoded, nothing re-encoded


@pytest.mark.parametrize(
    "target",
    [
        "/api/x%252fy",  # an identifier that itself contains "%2f"
        "/api/ontologies/a%2Fb%2Fc/download",
        "/api/ontologies/http%3A%2F%2Fexample.org%2Fa%3Bb/download",
        "/api/metrics/100%25",
        "/api/metrics/gross%2520margin",  # an identifier that contains "%20": a space is not a control character
        "/api/ontologies/http%3A%2F%2Fexample.org%2Fa%252520b/download",  # an IRI that contains "%2520"
        "/api/x/%2F",
    ],
)
def test_encoded_slash_percent_and_semicolon_are_data_under_api(target: str) -> None:
    route = classify(target)
    assert route.target is Target.API and route.upstream_target == target[len("/api") :]


@pytest.mark.parametrize(
    "target",
    [
        "/api/../idp/realms/platform/",
        "/api/%2e%2e/idp/realms/platform/",
        "/api/x%2f..%2f..%2fidp%2frealms%2fplatform%2f",
        "/api/x%2F%2e%2e%2F%2e%2e%2Fagentcore%2Fserve%2F",
        "/api/%252e%252e/idp/admin/",  # double encoding
        "/api/x%252f%252e%252e%252fy",
        "/api/x/%25252e%25252e/y",  # triple
        "/api/x/%2525252e%2525252e/y",
        "/api/x/%25252525252e%25252525252e/y",  # deeper than the entry looks: refused for the depth alone
        "/api/x/%2525252525252541/y",  # ...whatever it would end as
        "/api/x%5c..%5cy",
        "/api/x%255c..%255cy",  # a backslash after a second decoding
        "/api/x%255cy",  # ...on its own, without a dot segment
        "/api/x%25255cy",
        "/api/x\\y",
        "/api//x",
        "/api/x;y/z",
        "/api/x/..;/y",
        "/api/x/%2e/y",
        "/api/x%00",
        "/api/x%2500",  # a NUL after a second decoding
        "/api/x%250d%250aY",  # CR LF after a second decoding
        "/api/x%25250a",  # ...after a third
        "/api/x%2509y",
        "/api/x%257f",
        "/api/x%0d%0aInjected: 1",
    ],
)
def test_no_encoding_trick_under_api_names_another_resource(target: str) -> None:
    assert classify(target).target is Target.BAD_REQUEST


@pytest.mark.parametrize(
    "target",
    ["/api%2fnamespaces", "/api%2f..%2fidp/realms/platform/", "/API/namespaces", "/api./x", "/api"],
)
def test_only_the_literal_api_prefix_is_the_api(target: str) -> None:
    assert classify(target).target in {Target.NOT_FOUND, Target.BAD_REQUEST}


@pytest.mark.parametrize(
    ("target", "rest"),
    [("/files/", ""), ("/files/abc123", "abc123"), ("/files/abc123?x=1", "abc123?x=1"), ("/files/a/b", "a/b")],
)
def test_the_files_prefix_goes_to_the_download_handler_with_everything_after_it(target: str, rest: str) -> None:
    # /files/<ticket> (docs/cn/interfaces/api-auth.md section 7.3). Whether anything is served is the handler's
    # decision: in the default mode it answers 404 (test_forward.py), and the prefix is never a public file.
    route = classify(target)
    assert route.target is Target.FILES and route.upstream_target == rest


@pytest.mark.parametrize("target", ["/files", "/FILES/abc", "/files%2fabc", "/files./abc", "/Files/abc"])
def test_only_the_literal_files_prefix_is_the_download_route_and_no_spelling_is_a_page(target: str) -> None:
    assert classify(target).target is Target.NOT_FOUND
