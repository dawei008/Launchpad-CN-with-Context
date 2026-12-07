import asyncio
import json
from pathlib import Path

import pytest
from coa_entry import FORWARDED_TOKEN_HEADER
from yarl import URL

from .conftest import SSM_PREFIX, World, WorldFactory
from .rawhttp import get, raw_request


async def test_api_request_reaches_the_private_api_with_authorization_untouched(world: World) -> None:
    response = await world.client.post(
        "/api/namespaces/ns-1/query?limit=5&q=a%20b",
        data=b'{"query": "x"}',
        headers={"Authorization": "Bearer id.token.value", "Content-Type": "application/json", "X-Custom": "kept"},
    )
    assert response.status == 200
    assert (await response.json())["path"] == "/prod/namespaces/ns-1/query?limit=5&q=a%20b"
    (sent,) = world.api.requests
    assert sent.method == "POST"
    assert sent.header("authorization") == "Bearer id.token.value"  # the Lambda authorizer needs it as sent
    assert sent.header("content-type") == "application/json"
    assert sent.header("x-custom") == "kept"
    assert sent.header("content-length") == "14"
    assert sent.body == b'{"query": "x"}'


@pytest.mark.parametrize("method", ["GET", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"])
async def test_api_methods(world: World, method: str) -> None:
    response = await world.client.request(method, "/api/sources/DS%23abc")
    assert response.status == 200
    assert world.api.requests[0].method == method
    assert world.api.requests[0].raw_path == "/prod/sources/DS%23abc"


async def test_forwarding_metadata_is_set_by_the_entry_not_by_the_client(world: World) -> None:
    response = await world.client.get(
        "/api/x",
        headers={
            "X-Forwarded-For": "6.6.6.6",
            "X-Forwarded-Host": "evil.example",
            "X-Forwarded-Proto": "http",
            "X-Forwarded-Port": "80",
            "Forwarded": "for=6.6.6.6;host=evil.example",
            "X-Real-IP": "6.6.6.6",
            "x-apigw-api-id": "another-private-api",
            FORWARDED_TOKEN_HEADER: "client.supplied.token",
            "Cookie": "KEYCLOAK_IDENTITY=abc",
            "Connection": "keep-alive, X-Hop",
            "X-Hop": "1",
        },
    )
    assert response.status == 200
    (sent,) = world.api.requests
    assert sent.headers["x-forwarded-for"] == ["127.0.0.1"]
    assert sent.headers["x-forwarded-host"] == ["203.0.113.10:8443"]
    assert sent.headers["x-forwarded-proto"] == ["https"]
    assert sent.headers["x-forwarded-port"] == ["8443"]
    for absent in ("forwarded", "x-real-ip", "x-apigw-api-id", FORWARDED_TOKEN_HEADER.lower(), "cookie", "x-hop"):
        assert absent not in sent.headers, absent


async def test_api_response_headers_and_status_pass_through(world: World) -> None:
    response = await world.client.get("/api/x")
    assert response.headers["X-Upstream"] == "yes"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert len(response.headers["X-Coa-Entry-Request-Id"]) == 32


async def test_compressed_upstream_bodies_pass_through_unchanged(world: World) -> None:
    import gzip

    response = await world.client.get("/api/gzip", headers={"Accept-Encoding": "gzip"}, auto_decompress=False)
    assert response.headers["Content-Encoding"] == "gzip"
    assert json.loads(gzip.decompress(await response.read())) == {"compressed": True}
    assert world.api.requests[0].header("accept-encoding") == "gzip"


async def test_api_body_limit(make_world: WorldFactory) -> None:
    world = await make_world(env={"ENTRY_MAX_API_BODY_BYTES": "2048"})
    assert (await world.client.post("/api/upload", data=b"x" * 2048)).status == 200
    assert (await world.client.post("/api/upload", data=b"x" * 2049)).status == 413

    async def chunks():
        for _ in range(5):
            yield b"x" * 512

    assert (await world.client.post("/api/upload", data=chunks())).status == 413
    assert len(world.api.requests) == 1


async def test_chunked_upload_is_forwarded_with_a_length(world: World) -> None:
    async def chunks():
        yield b"abc"
        yield b"def"

    assert (await world.client.post("/api/upload", data=chunks())).status == 200
    (sent,) = world.api.requests
    assert sent.body == b"abcdef"
    assert sent.header("content-length") == "6"


async def test_api_parameter_absent_gives_503_and_idp_and_site_keep_working(make_world: WorldFactory) -> None:
    world = await make_world(register_backends=False, site={"index.html": b"<html>app</html>"})
    response = await world.client.get("/api/namespaces")
    assert response.status == 503
    # The caller is not authenticated at this point: the answer says nothing about the deployment's naming.
    assert SSM_PREFIX not in await response.text()
    assert (await world.client.get("/idp/realms/platform/.well-known/openid-configuration")).status == 200
    assert (await world.client.get("/")).status == 200
    assert (await world.client.get("/healthz")).status == 200


@pytest.mark.parametrize("value", ["ftp://host/x", "https://user:pw@host/prod", "https://host/prod?x=1", "not a url"])
async def test_invalid_api_parameter_is_treated_as_absent(make_world: WorldFactory, value: str) -> None:
    world = await make_world(parameters={f"{SSM_PREFIX}/api-invoke-url": value})
    assert (await world.client.get("/api/x")).status == 503


async def test_api_unreachable_is_502_and_slow_is_504(make_world: WorldFactory) -> None:
    world = await make_world(parameters={f"{SSM_PREFIX}/api-invoke-url": "http://127.0.0.1:9/prod"})
    assert (await world.client.get("/api/x")).status == 502
    slow = await make_world(env={"ENTRY_API_TIMEOUT_SECONDS": "1"})
    assert (await slow.client.get("/api/slow")).status == 504


async def test_idp_request_is_forwarded_with_path_query_cookies_and_forwarding_headers(world: World) -> None:
    response = await world.client.post(
        URL("/idp/realms/platform/protocol/openid-connect/token?x=%2Fy", encoded=True),
        data={"grant_type": "refresh_token", "client_id": "coa-web"},
        headers={"Cookie": "AUTH_SESSION_ID=abc", "X-Forwarded-For": "6.6.6.6", "Origin": "https://203.0.113.10:8443"},
    )
    assert response.status == 200
    (sent,) = world.idp.requests
    assert sent.raw_path == "/idp/realms/platform/protocol/openid-connect/token?x=%2Fy"  # no rewriting
    assert sent.header("cookie") == "AUTH_SESSION_ID=abc"
    assert sent.header("origin") == "https://203.0.113.10:8443"
    assert sent.headers["x-forwarded-for"] == ["127.0.0.1"]
    assert sent.headers["x-forwarded-proto"] == ["https"]
    assert sent.headers["x-forwarded-host"] == ["203.0.113.10:8443"]
    assert sent.headers["x-forwarded-port"] == ["8443"]
    assert b"grant_type=refresh_token" in sent.body


async def test_idp_redirects_are_passed_through_not_followed_and_all_cookies_survive(world: World) -> None:
    response = await world.client.get("/idp/realms/platform/redirect", allow_redirects=False)
    assert response.status == 302
    assert response.headers["Location"] == "https://203.0.113.10:8443/authenticate/?code=abc"
    cookies = response.headers.getall("Set-Cookie")
    assert len(cookies) == 2 and all("Path=/idp/realms/platform/" in cookie for cookie in cookies)
    # The identity provider sets its own framing and content policy; the entry adds none of the web app's.
    assert "Content-Security-Policy" not in response.headers


async def test_idp_resources_are_forwarded(world: World) -> None:
    assert (await world.client.get("/idp/resources/ab12c/login/keycloak.v2/css/styles.css")).status == 200
    assert world.idp.requests[0].raw_path == "/idp/resources/ab12c/login/keycloak.v2/css/styles.css"


@pytest.mark.parametrize(
    "target",
    [
        "/idp/admin/",
        "/idp/admin/master/console/",
        "/idp/admin/realms/platform/users",
        "/idp/realms/master/protocol/openid-connect/token",
        "/idp/realms/platform",
        "/idp/health/ready",
        "/idp/metrics",
        "/idp/",
        "/IDP/admin/",
        "/idp%2Fadmin/",
        "/%69dp/admin/",
        "/idp//admin/",
        "/idp./admin/",
        "/idp/admin./",
        "/idp/realms/platform./admin",
        "/idp/Realms/platform/",
        "/idp/realms/COA/protocol/openid-connect/token",
    ],
)
async def test_idp_paths_outside_the_two_prefixes_never_reach_the_identity_provider(world: World, target: str) -> None:
    status, _, body = await raw_request(world.port, get(target))
    assert status == 404
    assert world.idp.requests == []
    assert b"html" not in body.lower()  # not the single-page app's fallback either


@pytest.mark.parametrize(
    "target",
    [
        "/idp/realms/platform/../../admin/",
        "/idp/realms/platform/%2e%2e/%2e%2e/admin/",
        "/idp/realms/platform/..;/..;/admin/",
        "/idp/realms/platform/..%2f..%2fadmin/",
        "/idp/realms/platform/%252e%252e/admin/",
        "/idp/realms/platform//admin/",
        "/idp/realms/platform/../master/",
        "/idp/realms/platform/..%2fmaster",
        "/idp/realms/platform/%2e%2e/admin",
        "/idp/realms/platform/;x=/../../admin",
        "/idp/realms/platform/%c0%ae%c0%ae/admin/",
        "/idp/realms/platform/..%5cadmin",
        "/idp/resources/../admin/",
        "/api/x%2f..%2f..%2fidp%2fadmin",
        "/api/../idp/admin/",
        "/assets/../idp/admin/",
    ],
)
async def test_traversal_attempts_are_refused_before_any_upstream_call(world: World, target: str) -> None:
    status, _, _ = await raw_request(world.port, get(target))
    assert status == 400
    assert world.idp.requests == [] and world.api.requests == []


@pytest.mark.parametrize("method", ["PUT", "DELETE", "PATCH"])
async def test_idp_methods_are_limited(world: World, method: str) -> None:
    response = await world.client.request(method, "/idp/realms/platform/account/")
    assert response.status == 405
    assert response.headers["Allow"] == "GET, POST, OPTIONS"
    assert world.idp.requests == []


ACCOUNT = "/idp/realms/platform/account"
# What the three buttons of the provider's account page send (Keycloak 26.8, account console v3): "sign out"
# of one device, "sign out all devices", and "end the sessions" of one application.
ACCOUNT_PAGE_DELETES = [
    f"{ACCOUNT}/sessions",
    f"{ACCOUNT}/sessions/f-0Y-zeXqPEwV5WgoAYlZtzo",  # a session id as Keycloak 26.8 issues it
    f"{ACCOUNT}/sessions/_3EFUwf20IRKkpu651RvaQ2Y",
    f"{ACCOUNT}/sessions/-3EFUwf20IRKkpu651RvaQ2Y",
    f"{ACCOUNT}/sessions/0b6e8a52-7d1c-4c1e-9a35-3f1d2f6f0c11",  # and as earlier versions did
    f"{ACCOUNT}/sessions/" + "a" * 128,
    f"{ACCOUNT}/applications/launchpad-web/sessions",
    f"{ACCOUNT}/applications/coa-mcp-cli/sessions",
]


@pytest.mark.parametrize("target", ACCOUNT_PAGE_DELETES)
async def test_the_account_pages_sign_out_calls_reach_the_identity_provider(world: World, target: str) -> None:
    response = await world.client.delete(target, headers={"Authorization": "Bearer the-persons-own-token"})
    assert response.status == 200
    (sent,) = world.idp.requests
    assert (sent.method, sent.raw_path, sent.body) == ("DELETE", target, b"")
    assert sent.header("authorization") == "Bearer the-persons-own-token"
    assert sent.headers["x-forwarded-host"] == ["203.0.113.10:8443"]


@pytest.mark.parametrize("query", ["current=true", "current=false", "x=1", "current=true&current=false"])
async def test_an_account_sign_out_call_with_a_query_is_not_one_the_page_sends(world: World, query: str) -> None:
    # The API reads "current" (true: the caller's own session ends too); the page never sends it.
    for path in (f"{ACCOUNT}/sessions", f"{ACCOUNT}/sessions/abc", f"{ACCOUNT}/applications/launchpad-web/sessions"):
        response = await world.client.delete(URL(f"{path}?{query}", encoded=True))
        assert response.status == 405, path
        assert response.headers["Allow"] == "GET, POST, OPTIONS"
    assert world.idp.requests == []


async def test_a_bare_question_mark_after_an_account_sign_out_call_is_a_query_too(world: World) -> None:
    lines = [f"DELETE {ACCOUNT}/sessions? HTTP/1.1", "Host: 203.0.113.10:8443", "Connection: close", "", ""]
    status, _, _ = await raw_request(world.port, "\r\n".join(lines).encode("latin-1"))
    assert status == 405
    assert world.idp.requests == []


async def test_a_query_that_spells_an_allowed_path_does_not_make_another_path_one(world: World) -> None:
    assert (await world.client.delete(f"{ACCOUNT}/credentials/abc?x={ACCOUNT}/sessions")).status == 405
    assert world.idp.requests == []


@pytest.mark.parametrize(
    ("method", "target"),
    [
        # the rest of the account API: nothing the page of this realm sends, and each would change the account
        ("DELETE", f"{ACCOUNT}/credentials/5f0c1d2e"),
        ("PUT", f"{ACCOUNT}/credentials/5f0c1d2e/label"),
        ("DELETE", f"{ACCOUNT}/linked-accounts/some-provider"),
        ("DELETE", f"{ACCOUNT}/applications/launchpad-web/consent"),
        ("PUT", f"{ACCOUNT}/applications/launchpad-web/consent"),
        ("PUT", f"{ACCOUNT}/resources/abc/permissions"),
        ("DELETE", f"{ACCOUNT}/resources/abc"),
        ("DELETE", f"{ACCOUNT}/organizations/abc"),
        ("DELETE", f"{ACCOUNT}/groups/abc"),
        ("DELETE", f"{ACCOUNT}/verifiable-credentials/abc"),
        ("DELETE", f"{ACCOUNT}/issued-verifiable-credentials/abc"),
        ("DELETE", f"{ACCOUNT}"),
        ("DELETE", f"{ACCOUNT}/"),
        # other methods on the three paths
        ("PUT", f"{ACCOUNT}/sessions"),
        ("PATCH", f"{ACCOUNT}/sessions/abc"),
        ("HEAD", f"{ACCOUNT}/sessions"),
        ("PUT", f"{ACCOUNT}/applications/launchpad-web/sessions"),
        # other spellings of the three paths: only what the page sends is let through
        ("DELETE", f"{ACCOUNT}/sessions/"),
        ("DELETE", f"{ACCOUNT}/sessions/abc/"),
        ("DELETE", f"{ACCOUNT}/sessions/abc/def"),
        ("DELETE", f"{ACCOUNT}/sessions/devices/abc"),
        ("DELETE", f"{ACCOUNT}/Sessions"),
        ("DELETE", f"{ACCOUNT}/%73essions"),
        ("DELETE", f"{ACCOUNT}/sessions/a%62c"),
        ("DELETE", f"{ACCOUNT}/sessions/a%20b"),
        ("DELETE", f"{ACCOUNT}/sessions/a+b"),
        ("DELETE", f"{ACCOUNT}/sessions/a:b"),
        ("DELETE", f"{ACCOUNT}/sessions/a@b"),
        ("DELETE", f"{ACCOUNT}/sessions/a,b"),
        ("DELETE", f"{ACCOUNT}/sessions/a=b"),
        ("DELETE", f"{ACCOUNT}/sessions/a&b"),
        ("DELETE", f"{ACCOUNT}/sessions/a*b"),
        ("DELETE", f"{ACCOUNT}/sessions/a'b"),
        ("DELETE", f"{ACCOUNT}/sessions/a!b"),
        ("DELETE", f"{ACCOUNT}/sessions/a$b"),
        ("DELETE", f"{ACCOUNT}/sessions/(a)"),
        ("DELETE", f"{ACCOUNT}/sessions/a|b"),
        ("DELETE", f"{ACCOUNT}/sessions/a^b"),
        ("DELETE", f"{ACCOUNT}/sessions/a`b"),
        ("DELETE", f"{ACCOUNT}/sessions/{{a}}"),
        ("DELETE", f"{ACCOUNT}/sessions/<a>"),
        ("DELETE", f"{ACCOUNT}/sessions/[a]"),
        ("DELETE", f"{ACCOUNT}/sessions/..."),
        ("DELETE", f"{ACCOUNT}/sessions/.hidden"),
        ("DELETE", f"{ACCOUNT}/sessions/" + "a" * 129),
        ("DELETE", f"{ACCOUNT}/v1alpha1/sessions"),
        ("DELETE", f"{ACCOUNT}/v1alpha1/sessions/abc"),
        ("DELETE", f"{ACCOUNT}/applications/launchpad-web"),
        ("DELETE", f"{ACCOUNT}/applications/launchpad-web/sessions/"),
        ("DELETE", f"{ACCOUNT}/applications/launchpad-web/sessions/abc"),
        ("DELETE", f"{ACCOUNT}/applications/a/b/sessions"),
        ("DELETE", f"{ACCOUNT}/applications/sessions"),
        ("DELETE", f"{ACCOUNT}/x/sessions"),
        ("DELETE", "/idp/realms/platform/sessions"),
        ("DELETE", "/idp/realms/platform/x/account/sessions"),
        # everything else under the realm, and the static resources
        ("DELETE", "/idp/realms/platform/protocol/openid-connect/token"),
        ("DELETE", "/idp/realms/platform/protocol/openid-connect/logout"),
        ("DELETE", "/idp/realms/platform/clients-registrations/default/launchpad-web"),
        ("DELETE", "/idp/realms/platform/clients-registrations/openid-connect/launchpad-web"),
        ("PUT", "/idp/realms/platform/clients-registrations/default/launchpad-web"),
        ("DELETE", "/idp/realms/platform/authz/protection/resource_set/abc"),
        ("DELETE", "/idp/realms/platform/login-actions/registration"),
        ("DELETE", "/idp/resources/ab12c/account/sessions"),
        ("DELETE", "/idp/resources/realms/platform/account/sessions"),
    ],
)
async def test_no_other_method_and_no_other_path_under_the_identity_provider_is_opened(
    world: World, method: str, target: str
) -> None:
    response = await world.client.request(method, URL(target, encoded=True))
    assert response.status == 405, target
    assert world.idp.requests == []


@pytest.mark.parametrize(
    ("target", "status"),
    [
        # the administration API and the administration realm: no such path, whatever the method
        ("/idp/admin/realms/platform/users/5f0c1d2e", 404),
        ("/idp/admin/realms/platform/sessions/5f0c1d2e", 404),
        ("/idp/admin/realms/platform/users/5f0c1d2e/sessions", 404),
        ("/idp/realms/master/account/sessions", 404),
        ("/idp/realms/master/account/sessions/abc", 404),
        ("/idp/realms/other/account/sessions", 404),
        ("/idp/realms/Platform/account/sessions", 404),
        ("/IDP/realms/platform/account/sessions", 404),
        ("/idp/account/sessions", 404),
        ("/account/sessions", 404),
        # a path that would have to be normalized to become an allowed one, or to leave it
        ("/idp/realms/platform/account/sessions/../../../../admin/realms/platform/users/5f0c1d2e", 400),
        ("/idp/realms/platform/account/sessions/..", 400),
        ("/idp/realms/platform/account/sessions/%2e%2e", 400),
        ("/idp/realms/platform/account/sessions/..%2f..%2fcredentials%2fabc", 400),
        ("/idp/realms/platform/account/sessions/abc%2f..%2f..%2fcredentials%2fabc", 400),
        ("/idp/realms/platform/account/sessions/%252e%252e", 400),
        ("/idp/realms/platform/account/sessions;x=1", 400),
        ("/idp/realms/platform/account/sessions/abc;x=1", 400),
        ("/idp/realms/platform/account/sessions/abc%3Bx", 400),
        ("/idp/realms/platform/account//sessions", 400),
        ("/idp/realms/platform/account/sessions//abc", 400),
        ("/idp/realms/platform/account/credentials/../sessions/abc", 400),
        ("/idp/realms/master/../platform/account/sessions", 400),
        ("/idp/admin/../realms/platform/account/sessions", 400),
    ],
)
async def test_a_delete_reaches_nothing_outside_the_one_realms_account_page(
    world: World, target: str, status: int
) -> None:
    request = "\r\n".join([f"DELETE {target} HTTP/1.1", "Host: 203.0.113.10:8443", "Connection: close", "", ""])
    answered, _, _ = await raw_request(world.port, request.encode("latin-1"))
    assert answered == status, target
    assert world.idp.requests == [] and world.api.requests == []


async def test_the_refusal_names_what_the_path_takes(world: World) -> None:
    response = await world.client.put(f"{ACCOUNT}/sessions")
    assert response.status == 405
    assert response.headers["Allow"] == "GET, POST, OPTIONS, DELETE"


async def test_a_header_cannot_turn_another_method_into_an_account_sign_out(world: World) -> None:
    for name in ("X-HTTP-Method-Override", "X-Method-Override", "X-HTTP-Method"):
        response = await world.client.post(f"{ACCOUNT}/sessions/abc", headers={name: "DELETE"})
        assert response.status == 200
    assert [sent.method for sent in world.idp.requests] == ["POST"] * 3
    assert all(
        sent.header(name) is None
        for sent in world.idp.requests
        for name in ("x-http-method-override", "x-method-override", "x-http-method")
    )


async def test_an_account_sign_out_call_with_a_body_is_bounded_like_every_request_to_the_provider(world: World) -> None:
    over = await world.client.delete(f"{ACCOUNT}/sessions", data=b"x" * (64 * 1024 + 1))
    assert over.status == 413
    assert world.idp.requests == []


async def test_without_a_bundled_identity_provider_the_account_calls_do_not_exist(make_world: WorldFactory) -> None:
    world = await make_world(env={"ENTRY_IDP_ORIGIN": ""})
    assert (await world.client.delete(f"{ACCOUNT}/sessions")).status == 404
    assert world.idp.requests == []


async def test_no_variable_names_another_realm_to_forward(make_world: WorldFactory) -> None:
    """ENTRY_IDP_REALM is not read: the one realm stays the one realm, and the name it gives stays 404."""
    world = await make_world(env={"ENTRY_IDP_REALM": "lab"}, site={"index.html": b"x"})

    target = "/idp/realms/platform/protocol/openid-connect/auth?client_id=coa-web&scope=openid"
    assert (await world.client.get(target)).status == 200
    assert [request.raw_path for request in world.idp.requests] == [target]
    assert (await world.client.get("/idp/resources/abc12/login/styles.css")).status == 200

    world.idp.requests.clear()
    for other in ("lab", "coa", "master", "platformx", "Platform", "platform-2"):
        response = await world.client.get(f"/idp/realms/{other}/.well-known/openid-configuration")
        assert response.status == 404, other
    for traversal in (
        "/idp/realms/platform/../master/",
        "/idp/realms/platform/..%2fmaster",
        "/idp/realms/platform//admin/",
    ):
        status, _, _ = await raw_request(world.port, get(traversal))
        assert status == 400, traversal
    assert world.idp.requests == []


async def test_the_one_realm_is_forwarded_and_another_realm_name_is_not(world: World) -> None:
    assert (await world.client.get("/idp/realms/platform/.well-known/openid-configuration")).status == 200
    assert (await world.client.get("/idp/realms/coa/.well-known/openid-configuration")).status == 404
    assert [request.raw_path for request in world.idp.requests] == [
        "/idp/realms/platform/.well-known/openid-configuration"
    ]


async def test_without_a_bundled_identity_provider_its_paths_do_not_exist(make_world: WorldFactory) -> None:
    # A deployment that signs in elsewhere has nothing under /idp/: 404 like any unknown path, not "unavailable".
    world = await make_world(env={"ENTRY_IDP_ORIGIN": ""}, site={"index.html": b"x"})
    for path in ("/idp/realms/platform/.well-known/openid-configuration", "/idp/resources/abc/login.css"):
        response = await world.client.get(path)
        assert response.status == 404, path
    assert world.idp.requests == []
    assert (await world.client.get("/")).status == 200


async def test_client_leaving_during_an_api_call_does_not_break_the_entry(world: World) -> None:
    task = asyncio.create_task(world.client.get("/api/slow"))
    await asyncio.sleep(0.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await world.client.get("/healthz")).status == 200


async def test_empty_body_with_a_declared_length_of_zero(world: World) -> None:
    request = (
        b"POST /api/namespaces HTTP/1.1\r\nHost: 203.0.113.10:8443\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
    )
    status, _, _ = await raw_request(world.port, request)
    assert status == 200
    (sent,) = world.api.requests
    assert sent.method == "POST" and sent.body == b"" and sent.header("content-length") == "0"


async def test_expect_header_is_answered_by_the_entry_and_not_forwarded(world: World) -> None:
    response = await world.client.post("/api/upload", data=b"payload", expect100=True)
    assert response.status == 200
    (sent,) = world.api.requests
    assert sent.body == b"payload" and sent.header("expect") is None


@pytest.mark.parametrize("method", ["TRACE", "PROPFIND", "CONNECT", "MKCOL", "LOCK"])
async def test_api_methods_outside_the_rest_set_are_refused(world: World, method: str) -> None:
    status, headers, _ = await raw_request(
        world.port, f"{method} /api/namespaces HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n".encode()
    )
    assert status == 405 and "POST" in headers["allow"]
    assert world.api.requests == []


@pytest.mark.parametrize("target", ["/api/x", "/idp/realms/platform/account/"])
async def test_headers_that_could_override_the_request_or_the_client_address_are_dropped(
    world: World, target: str
) -> None:
    sent_by_client = {
        "X_Forwarded_For": "6.6.6.6",
        "X_FORWARDED_HOST": "evil.example",
        "X-Original-URL": "/idp/admin/",
        "X-Rewrite-URL": "/idp/admin/",
        "X-HTTP-Method-Override": "DELETE",
        "X-Method-Override": "DELETE",
        "X-Amz-Security-Token": "client-token",
        "X-Amz-Date": "20260101T000000Z",
        "Via": "1.1 evil",
        "True-Client-IP": "6.6.6.6",
        "X-Client-IP": "6.6.6.6",
        "X_Amzn_Bedrock_AgentCore_Runtime_Custom_Coa_User_Token": "client.supplied.token",
        "X-Kept": "yes",
    }
    response = await world.client.get(target, headers=sent_by_client)
    assert response.status == 200
    (sent,) = (world.api if target.startswith("/api") else world.idp).requests
    for name in sent_by_client:
        if name != "X-Kept":
            assert name.lower() not in sent.headers, name
    assert sent.header("x-kept") == "yes"
    assert sent.headers["x-forwarded-for"] == ["127.0.0.1"]


async def test_no_software_banner_from_the_entry_or_from_upstream(world: World) -> None:
    for path in ("/healthz", "/", "/api/x", "/idp/realms/platform/account/", "/idp/admin/", "/api/../x"):
        status, headers, _ = await raw_request(world.port, get(path))
        assert headers["server"] == "coa-entry", (path, status)
        assert "x-powered-by" not in headers


async def test_a_decoded_newline_in_the_path_gets_the_entrys_refusal(world: World) -> None:
    status, headers, body = await raw_request(world.port, get("/idp/realms/platform/x%0d%0aSet-Cookie:%20a=b"))
    assert status == 400 and headers["server"] == "coa-entry" and b"Bad request" in body
    assert world.idp.requests == []


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE"])
async def test_health_is_read_only(world: World, method: str) -> None:
    assert (await world.client.request(method, "/healthz")).status == 405
    assert (await world.client.head("/healthz")).status == 200


WEB_APP_PATHS = sorted(
    {entry["path"] for entry in json.loads((Path(__file__).parent / "data" / "webapp_api_paths.json").read_text())}
)


@pytest.mark.parametrize("path", WEB_APP_PATHS)
async def test_the_private_api_receives_the_web_apps_path_exactly_as_the_browser_sent_it(
    world: World, path: str
) -> None:
    """Identifiers travel as one percent-encoded segment (an ontology IRI: %3A, %2F, %23, even %25). Over a raw
    socket, so that no client library touches the bytes on the way in; the fake API reports what arrived."""
    status, _, body = await raw_request(world.port, get(path + "?next=a%2Fb"))
    assert status == 200
    (sent,) = world.api.requests
    assert sent.raw_path == "/prod" + path[len("/api") :] + "?next=a%2Fb"
    assert json.loads(body)["path"] == sent.raw_path


@pytest.mark.parametrize(
    "target",
    [
        "/api/%2e%2e/idp/realms/platform/",
        "/api/x%2f..%2f..%2fidp%2frealms%2fplatform%2f",
        "/api/%252e%252e/%252e%252e/other-stage/",
        "/api/x%252f%252e%252e%252f%252e%252e%252fagentcore%252fserve%252f",
        "/api/x%255c..%255cy",
        "/api/x;y/z",
        "/api/x%2500",
        "/api/x%250d%250aInjected:%25201",
        "/idp/realms/platform/protocol%3Bx=1/openid-connect/certs",
    ],
)
async def test_encoding_tricks_under_api_reach_no_backend_at_all(world: World, target: str) -> None:
    status, _, _ = await raw_request(world.port, get(target))
    assert status == 400
    assert world.api.requests == [] and world.idp.requests == [] and world.agentcore.requests == []


@pytest.mark.parametrize("target", ["/files/abc123", "/files/", "/files"])
async def test_the_reserved_files_prefix_answers_404_and_is_not_the_web_app(world: World, target: str) -> None:
    status, _, body = await raw_request(world.port, get(target))
    assert status == 404 and b"<!doctype html>" not in body.lower()
    assert world.api.requests == []


# ── The default mode (docs/cn/interfaces/api-auth.md applies only to entry-iam) ──────────────────────────────


async def test_in_the_default_mode_api_requests_pass_through_unsigned_and_no_route_table_is_consulted(
    world: World,
) -> None:
    """``ENTRY_API_AUTH`` unset: the API has its Lambda authorizer, the client's Authorization goes through
    unsigned, the two header names of the IAM mode are ordinary headers, and no route table is consulted."""
    response = await world.client.post(
        "/api/anything/the-api/may-or-may-not/know?x=a+b",
        data=b'{"q": 1}',
        headers={
            "Authorization": "Bearer id.token.value",
            "Content-Type": "application/json",
            "X-Coa-Authorizer-Context": "v1.client-value",
            "X-Coa-User-Authorization": "Bearer other",
        },
    )
    assert response.status == 200
    (sent,) = world.api.requests
    assert sent.raw_path == "/prod/anything/the-api/may-or-may-not/know?x=a+b"  # not rewritten, not signed
    assert sent.header("authorization") == "Bearer id.token.value"
    assert sent.header("x-coa-authorizer-context") == "v1.client-value"
    assert sent.header("x-coa-user-authorization") == "Bearer other"
    assert sent.header("x-amz-date") is None and sent.header("x-amz-security-token") is None
    assert world.authorizer is None and world.iam_api is None


def test_the_mode_is_passthrough_unless_stated_and_a_typo_is_refused() -> None:
    from coa_entry.config import ConfigError, load_config

    base = {
        "ENTRY_PUBLIC_ORIGIN": "https://203.0.113.10:8443",
        "AWS_REGION": "cn-northwest-1",
        "ENTRY_ALLOW_PLAINTEXT": "true",
    }
    assert load_config(base).api_auth == "passthrough"
    assert load_config({**base, "ENTRY_API_AUTH": "passthrough"}).api_auth == "passthrough"
    assert load_config({**base, "ENTRY_API_AUTH": "entry-iam"}).api_auth == "entry-iam"
    for value in ("", " entry-iam", "Entry-IAM", "iam", "on", "true"):
        with pytest.raises(ConfigError, match="ENTRY_API_AUTH"):
            load_config({**base, "ENTRY_API_AUTH": value})
    with pytest.raises(ConfigError, match="ENTRY_LAMBDA_ENDPOINT"):
        load_config({**base, "ENTRY_LAMBDA_ENDPOINT": "http://lambda.example.test"})
    # Sending the API call somewhere else than the invoke URL's host is for tests with the test-only switch.
    with pytest.raises(ConfigError, match="ENTRY_API_CONNECT_URL"):
        load_config({**base, "ENTRY_API_CONNECT_URL": "https://elsewhere.example"})
    insecure = {**base, "ENTRY_ALLOW_INSECURE_BACKENDS": "true", "ENTRY_API_CONNECT_URL": "http://127.0.0.1:9/"}
    assert load_config(insecure).api_connect_url == "http://127.0.0.1:9"


async def test_in_the_default_mode_nothing_of_the_iam_code_is_even_constructed(
    make_world: WorldFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default mode is not "the IAM mode with a switch off": the authorizer client, the signed-API handler,
    the route table and the download handler are never created, and /files/ is a plain 404."""
    import coa_entry.app as app_module
    from coa_entry.api_routes import ApiRouteTable

    def forbidden(name: str):
        def fail(*_args: object, **_kwargs: object) -> None:
            raise AssertionError(f"{name} was used in the default mode")

        return fail

    for name in ("AuthorizedApi", "AuthorizerClient", "Downloads"):
        monkeypatch.setattr(app_module, name, forbidden(name))
    monkeypatch.setattr(ApiRouteTable, "load", forbidden("ApiRouteTable.load"))

    world = await make_world(site={"index.html": b"<!doctype html><title>COA</title>"})
    response = await world.client.get("/api/namespaces", headers={"Authorization": "Bearer id.token.value"})
    assert response.status == 200 and world.api.requests[-1].header("authorization") == "Bearer id.token.value"
    for target in ("/files/ontology." + "A" * 43, "/files/", "/files/x?y=1"):
        response = await world.client.get(target, headers={"Authorization": "Bearer id.token.value"})
        assert response.status == 404
        assert "<!doctype html>" not in (await response.text()).lower()
    # None of the parameters of the IAM mode was read.
    assert all(
        "authorizer" not in name and "download-bucket" not in name for names in world.parameter_reads for name in names
    )


# ── /idp/ request bodies: public route, small cap ─────────────────────────────────────────────────────────────

IDP_TOKEN = "/idp/realms/platform/protocol/openid-connect/token"
FORM = "Content-Type: application/x-www-form-urlencoded"


def test_the_idp_body_cap_defaults_to_64_kib() -> None:
    """The largest body in the flows the entry forwards is about 1.5 KiB (measured with the identity provider's
    local gate: account page 1484 bytes, token requests up to 727, login and required actions 79)."""
    from coa_entry.config import load_config

    base = {
        "ENTRY_PUBLIC_ORIGIN": "https://203.0.113.10:8443",
        "AWS_REGION": "cn-northwest-1",
        "ENTRY_ALLOW_PLAINTEXT": "true",
    }
    assert load_config(base).max_idp_body_bytes == 64 * 1024
    assert load_config({**base, "ENTRY_MAX_IDP_BODY_BYTES": "1048576"}).max_idp_body_bytes == 1024 * 1024


async def test_an_idp_body_declared_over_the_cap_is_refused_before_a_byte_of_it_is_read(world: World) -> None:
    """The body is announced and never sent: the 413 arrives all the same, so nothing was waited for or held."""
    reader, writer = await asyncio.open_connection("127.0.0.1", world.port)
    writer.write(f"POST {IDP_TOKEN} HTTP/1.1\r\nHost: x\r\n{FORM}\r\nContent-Length: {64 * 1024 + 1}\r\n\r\n".encode())
    await writer.drain()
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=3)
    writer.close()
    assert head.startswith(b"HTTP/1.1 413 ")
    assert world.idp.requests == []


async def test_a_chunked_idp_body_is_refused_as_soon_as_it_passes_the_cap(world: World) -> None:
    """Chunked bodies are collected before forwarding; collection stops at the cap. The client goes on to offer
    4 MiB and is answered after the first chunk that crosses 64 KiB."""
    reader, writer = await asyncio.open_connection("127.0.0.1", world.port)
    writer.write(f"POST {IDP_TOKEN} HTTP/1.1\r\nHost: x\r\n{FORM}\r\nTransfer-Encoding: chunked\r\n\r\n".encode())
    chunk = b"8000\r\n" + b"a" * 0x8000 + b"\r\n"  # 32 KiB
    for _ in range(3):  # 96 KiB offered; the rest of the 4 MiB is never sent
        writer.write(chunk)
    await writer.drain()
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=3)
    writer.close()
    assert head.startswith(b"HTTP/1.1 413 ")
    assert world.idp.requests == []


@pytest.mark.parametrize("chunked", [False, True], ids=["content-length", "chunked"])
async def test_an_idp_body_of_exactly_the_cap_and_the_largest_real_one_pass(world: World, chunked: bool) -> None:
    for size in (1484, 64 * 1024):  # the largest measured body; the cap itself
        body = b"a" * size
        head = f"POST {IDP_TOKEN} HTTP/1.1\r\nHost: x\r\n{FORM}\r\nConnection: close\r\n"
        if chunked:
            framed = f"{size:x}\r\n".encode() + body + b"\r\n0\r\n\r\n"
            request = (head + "Transfer-Encoding: chunked\r\n\r\n").encode() + framed
        else:
            request = (head + f"Content-Length: {size}\r\n\r\n").encode() + body
        status, _, _ = await raw_request(world.port, request)
        assert status == 200
        assert len(world.idp.requests[-1].body) == size
