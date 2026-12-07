"""``/api/`` in entry-iam mode: the entry asks the authorizer, signs the call, and tells the wrapper what it asked.

The API fake verifies the signature with its own SigV4 implementation, dispatches like API Gateway and runs the
backend half's real wrapper (``coa_common.api_auth_wrapper``) in front of an echoing handler - so an answer of 200
here means the two halves agreed on the header encoding, the route and the caller.
"""

from __future__ import annotations

import json

import pytest

from .conftest import World
from .fakes_iam import ACCOUNT, API_ID, AUTHORIZER_ARN, PARTITION, STAGE, allow
from .rawhttp import raw_request

NS = "0b6f5c0e-1111-4222-8333-444455556666"
ARN_PREFIX = f"arn:{PARTITION}:execute-api:cn-northwest-1:{ACCOUNT}:{API_ID}/{STAGE}"


def request_bytes(method: str, target: str, *headers: str, body: bytes = b"") -> bytes:
    lines = [f"{method} {target} HTTP/1.1", "Host: 203.0.113.10:8443", "Connection: close", *headers]
    if body:
        lines.append(f"Content-Length: {len(body)}")
    return "\r\n".join([*lines, "", ""]).encode("latin-1") + body


async def call(world: World, method: str, target: str, *headers: str, body: bytes = b"") -> tuple[int, dict, object]:
    status, response_headers, raw = await raw_request(world.port, request_bytes(method, target, *headers, body=body))
    try:
        return status, response_headers, json.loads(raw)
    except ValueError:
        return status, response_headers, raw


async def test_an_allowed_request_reaches_the_handler_with_the_authorizer_context_and_the_users_token(
    iam_world: World,
) -> None:
    status, _, answer = await call(
        iam_world, "GET", f"/api/namespaces/{NS}/metrics?limit=5", "Authorization: Bearer alice"
    )
    assert status == 200, (answer, iam_world.iam_api.problems, iam_world.authorizer.problems)
    # What the stock handler sees behind the wrapper: exactly what API Gateway's Lambda authorizer gives it.
    assert answer["authorizer"] == {
        "userId": "alice@example.com",
        "sub": "sub-alice",
        "email": "alice@example.com",
        "groups": "analysts,stewards",
        "globalRoles": "",
        "tokenType": "jwt",
        "principalId": "alice@example.com",
        "integrationLatency": answer["authorizer"]["integrationLatency"],
    }
    assert isinstance(answer["authorizer"]["integrationLatency"], int)
    assert answer["authorization"] == "Bearer alice"
    assert (answer["httpMethod"], answer["resource"]) == ("GET", "/namespaces/{namespaceId}/metrics")
    assert answer["pathParameters"] == {"namespaceId": NS}
    assert answer["queryStringParameters"] == {"limit": "5"}
    assert "X-Coa-Authorizer-Context" not in answer["headerNames"]  # the wrapper removed the entry's headers

    # What the authorizer was asked (docs/cn/interfaces/api-auth.md section 3 step 2).
    (event,) = iam_world.authorizer.events
    assert event == {
        "type": "REQUEST",
        "methodArn": f"{ARN_PREFIX}/GET/namespaces/{NS}/metrics",
        "httpMethod": "GET",
        "resource": "/namespaces/{namespaceId}/metrics",
        "path": f"/namespaces/{NS}/metrics",
        "pathParameters": {"namespaceId": NS},
        "queryStringParameters": {"limit": "5"},
        "headers": {"Authorization": "Bearer alice"},
    }
    assert AUTHORIZER_ARN.endswith("coa-dev-authorizer")
    assert iam_world.authorizer.problems == [] and iam_world.iam_api.problems == []


@pytest.mark.parametrize("token", ["Bearer mallory", "Basic YWxpY2U6cHc=", "alice", "Bearer "])
async def test_a_denied_request_gets_the_stock_403_and_the_api_is_never_called(iam_world: World, token: str) -> None:
    status, headers, answer = await call(iam_world, "GET", f"/api/namespaces/{NS}/metrics", f"Authorization: {token}")
    assert (status, answer) == (
        403,
        {"Message": "User is not authorized to access this resource with an explicit deny"},
    )
    assert headers["cache-control"] == "no-store"
    assert len(iam_world.authorizer.events) == 1 and iam_world.iam_api.requests == []


async def test_without_an_authorization_header_the_answer_is_401_and_nobody_is_asked(iam_world: World) -> None:
    status, _, answer = await call(iam_world, "GET", f"/api/namespaces/{NS}/metrics")
    assert (status, answer) == (401, {"message": "Unauthorized"})
    assert iam_world.authorizer.events == [] and iam_world.iam_api.requests == []


async def test_allow_is_only_what_the_contract_calls_an_allow(iam_world: World) -> None:
    def answers():
        event = {"methodArn": f"{ARN_PREFIX}/GET/namespaces/{NS}/metrics"}
        good = allow(event)
        yield {**good, "principalId": ""}
        yield {**good, "principalId": None}
        yield {key: value for key, value in good.items() if key != "principalId"}
        yield {**good, "policyDocument": {"Statement": []}}
        yield {**good, "policyDocument": {"Statement": [good["policyDocument"]["Statement"][0]] * 2}}
        yield {**good, "policyDocument": {"Statement": [{"Effect": "Allow", "Action": "*"}]}}
        yield {**good, "policyDocument": {"Statement": [{"Effect": "Allow", "Action": ["execute-api:Invoke"]}]}}
        yield {**good, "policyDocument": {"Statement": [{"Effect": "allow", "Action": "execute-api:Invoke"}]}}
        yield {**good, "policyDocument": {"Statement": {"Effect": "Allow", "Action": "execute-api:Invoke"}}}
        yield {**good, "policyDocument": None}
        yield []
        yield "Allow"
        yield None

    for document in answers():
        iam_world.authorizer.decide = lambda _event, document=document: document
        status, _, answer = await call(iam_world, "GET", f"/api/namespaces/{NS}/metrics", "Authorization: Bearer alice")
        assert status == 403, document
        assert answer == {"Message": "User is not authorized to access this resource with an explicit deny"}
    assert iam_world.iam_api.requests == []


async def test_the_authorizer_being_unavailable_is_a_500_and_the_api_is_not_called(iam_world: World, caplog) -> None:
    target = f"/api/namespaces/{NS}/metrics"
    for break_it in (
        lambda a: setattr(a, "function_error", True),
        lambda a: setattr(a, "status", 429),
        lambda a: setattr(a, "status", 500),
        lambda a: setattr(a, "raw_payload", b"not json"),
        lambda a: setattr(a, "raw_payload", b"\xff\xfe"),
    ):
        iam_world.authorizer.function_error, iam_world.authorizer.status = False, 200
        iam_world.authorizer.raw_payload = None
        break_it(iam_world.authorizer)
        status, _, answer = await call(iam_world, "GET", target, "Authorization: Bearer alice")
        assert (status, answer) == (500, {"message": "Internal server error"})
    assert iam_world.iam_api.requests == []
    # A function error's payload quotes the event; none of it is logged.
    assert "Bearer alice" not in caplog.text and "boom while handling" not in caplog.text


METRICS_ARN = f"{ARN_PREFIX}/GET/namespaces/{NS}/metrics"


@pytest.mark.parametrize(
    "resource",
    [
        METRICS_ARN,  # exactly the method asked about
        f"{ARN_PREFIX}/*",  # what the stock authorizer returns: every method of the stage
        f"{ARN_PREFIX}/GET/*",
        f"{ARN_PREFIX}/???/namespaces/*/metrics",
        "*",
        [f"{ARN_PREFIX}/POST/*", f"{ARN_PREFIX}/GET/*"],  # a list: one of them covers it
    ],
)
async def test_an_allow_whose_resource_covers_the_method_is_an_allow(iam_world: World, resource: object) -> None:
    def decide(event):
        document = allow(event)
        document["policyDocument"]["Statement"][0]["Resource"] = resource
        return document

    iam_world.authorizer.decide = decide
    status, _, _ = await call(iam_world, "GET", f"/api/namespaces/{NS}/metrics", "Authorization: Bearer alice")
    assert status == 200


@pytest.mark.parametrize(
    "change",
    [
        {"Resource": METRICS_ARN.replace(API_ID, "otherapi00")},  # another API
        {"Resource": METRICS_ARN.replace(f"/{STAGE}/", "/other/")},  # another stage
        {"Resource": f"{ARN_PREFIX}/POST/*"},  # another method
        {"Resource": f"{ARN_PREFIX}/GET/namespaces/{NS}"},  # a prefix of the path, no wildcard
        {"Resource": METRICS_ARN + "/more"},
        {"Resource": METRICS_ARN.replace("execute-api", "execute.api").replace("-", ".")},  # no regular expressions
        {"Resource": f"{ARN_PREFIX}/[A-Z]*"},
        {"Resource": ""},
        {"Resource": []},
        {"Resource": [f"{ARN_PREFIX}/POST/*", 7]},
        {"Resource": {"arn": METRICS_ARN}},
        {"Resource": None},
        {"NotResource": f"{ARN_PREFIX}/POST/*", "Resource": METRICS_ARN},
        {"Condition": {"IpAddress": {"aws:SourceIp": "203.0.113.0/24"}}},  # cannot be evaluated here: refused
        {"Condition": {}},
    ],
    ids=lambda change: next(iter(change)) + ":" + str(next(iter(change.values())))[-24:],
)
async def test_an_allow_for_something_else_or_with_a_condition_is_not_an_allow(iam_world: World, change: dict) -> None:
    """Stricter than the contract's step 3, which looks at effect and action only. API Gateway
    would evaluate the policy against the method ARN; the stock authorizer returns ``<api>/<stage>/*``."""

    def decide(event):
        document = allow(event)
        document["policyDocument"]["Statement"][0].update(change)
        return document

    iam_world.authorizer.decide = decide
    status, _, answer = await call(iam_world, "GET", f"/api/namespaces/{NS}/metrics", "Authorization: Bearer alice")
    assert status == 403
    assert answer == {"Message": "User is not authorized to access this resource with an explicit deny"}
    assert iam_world.iam_api.requests == []


async def test_an_allow_without_a_resource_is_not_an_allow(iam_world: World) -> None:
    def decide(event):
        document = allow(event)
        del document["policyDocument"]["Statement"][0]["Resource"]
        return document

    iam_world.authorizer.decide = decide
    status, _, _ = await call(iam_world, "GET", f"/api/namespaces/{NS}/metrics", "Authorization: Bearer alice")
    assert status == 403 and iam_world.iam_api.requests == []


@pytest.mark.parametrize(
    ("groups_bytes", "pieces", "chunked"),
    [
        (600, (300,), False),  # two writes
        (600, (300,), True),  # the same without a Content-Length
        (3000, (1000, 1000), False),  # three
        (4000, (1,) * 50, False),  # the first fifty bytes one at a time
        (4000, (16384,), False),  # smaller than a TLS record: one piece after all
    ],
)
async def test_an_authorizer_answer_that_arrives_in_pieces_is_read_to_its_end(
    iam_world: World, groups_bytes: int, pieces: tuple[int, ...], chunked: bool
) -> None:
    """One read returns what has arrived, not the answer. From the real Lambda endpoint anything
    over a TLS record (16 KiB) always comes in pieces, and a smaller answer can."""
    groups = ",".join(f"group-{index:04d}" for index in range(groups_bytes // 11))
    iam_world.authorizer.decide = lambda event: allow(event, groups=groups)
    iam_world.authorizer.pieces, iam_world.authorizer.chunked = pieces, chunked
    status, _, answer = await call(iam_world, "GET", f"/api/namespaces/{NS}/metrics", "Authorization: Bearer alice")
    assert status == 200, answer
    assert answer["authorizer"]["groups"] == groups  # every byte of the context reached the handler


async def test_an_authorizer_answer_larger_than_a_tls_record_is_read_whole(iam_world: World) -> None:
    """20 KB split at 16 KB, as TLS would: the answer is complete (and then too large for the header - which
    is a decision about a complete answer, not a failure to read it)."""
    import base64
    import os

    filler = base64.b64encode(os.urandom(15000)).decode()  # 20 000 bytes that do not compress below the limit
    iam_world.authorizer.decide = lambda event: allow(event, groups=filler)
    iam_world.authorizer.pieces = (16384,)
    status, _, answer = await call(iam_world, "GET", f"/api/namespaces/{NS}/metrics", "Authorization: Bearer alice")
    assert (status, answer) == (403, {"message": "Authorization context too large"})


async def test_the_authorizer_answer_is_read_up_to_its_limit_and_not_beyond(iam_world: World) -> None:
    limit = 256 * 1024
    target = f"/api/namespaces/{NS}/metrics"

    def answer_of(size: int) -> bytes:
        document = allow({"methodArn": f"{ARN_PREFIX}/GET/namespaces/{NS}/metrics"}, groups="")
        empty = len(json.dumps(document).encode())
        document["context"]["groups"] = "g" * (size - empty)
        return json.dumps(document).encode()

    iam_world.authorizer.pieces = (16384,) * 20  # many pieces, as it would arrive
    iam_world.authorizer.raw_payload = answer_of(limit)
    assert len(iam_world.authorizer.raw_payload) == limit
    # Exactly at the limit: read whole and judged as an answer - whatever the judgement, not "unavailable".
    status, _, answer = await call(iam_world, "GET", target, "Authorization: Bearer alice")
    assert (status, answer) == (403, {"message": "Authorization context too large"})
    iam_world.authorizer.raw_payload = answer_of(limit + 1)
    status, _, answer = await call(iam_world, "GET", target, "Authorization: Bearer alice")
    assert (status, answer) == (500, {"message": "Internal server error"})


async def test_read_up_to_stops_one_byte_past_the_limit() -> None:
    import asyncio

    from coa_entry.proxying import read_up_to

    def stream(*pieces: bytes) -> asyncio.StreamReader:
        reader = asyncio.StreamReader()
        for piece in pieces:
            reader.feed_data(piece)
        reader.feed_eof()
        return reader

    assert await read_up_to(stream(), 10) == b""  # type: ignore[arg-type]
    assert await read_up_to(stream(b"abc", b"def"), 10) == b"abcdef"  # type: ignore[arg-type]
    assert await read_up_to(stream(b"abcde", b"fghij"), 10) == b"abcdefghij"  # type: ignore[arg-type]
    assert await read_up_to(stream(b"abcde", b"fghij", b"klm"), 10) == b"abcdefghijk"  # type: ignore[arg-type]
    assert await read_up_to(stream(b"a" * 100), 10) == b"a" * 11  # type: ignore[arg-type]


async def test_an_authorization_header_over_8192_bytes_is_refused_before_anybody_is_asked(iam_world: World) -> None:
    exactly = "Bearer " + "a" * (8192 - 7)
    status, _, _ = await call(iam_world, "GET", f"/api/namespaces/{NS}/metrics", f"Authorization: {exactly}")
    assert status == 403 and len(iam_world.authorizer.events) == 1  # at the limit: asked (and denied)
    status, _, answer = await call(iam_world, "GET", f"/api/namespaces/{NS}/metrics", f"Authorization: {exactly}a")
    assert (status, answer) == (431, {"message": "Request header too large"})
    assert len(iam_world.authorizer.events) == 1 and iam_world.iam_api.requests == []


@pytest.mark.parametrize(
    "context",
    [
        {"userId": "alice@example.com", "canViewSource": True},
        {"userId": "alice@example.com", "count": 3},
        {"userId": "alice@example.com", "groups": ["analysts"]},
        {"userId": "alice@example.com", "nested": {"a": "b"}},
        {"userId": "alice@example.com", "nothing": None},
        {"principalId": "smuggled"},
        ["userId"],
        "context",
        None,
    ],
)
async def test_a_context_that_is_not_an_object_of_strings_is_forbidden_not_converted(
    iam_world: World, context: object, caplog
) -> None:
    def decide(event):
        return {**allow(event), "context": context}

    iam_world.authorizer.decide = decide
    status, _, answer = await call(iam_world, "GET", f"/api/namespaces/{NS}/metrics", "Authorization: Bearer alice")
    assert (status, answer) == (403, {"message": "Forbidden"})
    assert iam_world.iam_api.requests == []
    assert "authorizer_context_not_strings" in caplog.text


async def test_a_context_too_large_for_the_header_is_compressed_and_beyond_that_refused(iam_world: World) -> None:
    import os

    target = f"/api/namespaces/{NS}/metrics"
    # Compressible: does not fit as v1, fits as v1z - and the wrapper restores every byte of it.
    long_groups = ",".join(f"group-{index:05d}" for index in range(2000))
    iam_world.authorizer.decide = lambda event: allow(event, groups=long_groups)
    status, _, answer = await call(iam_world, "GET", target, "Authorization: Bearer alice")
    assert status == 200 and answer["authorizer"]["groups"] == long_groups
    sent = iam_world.iam_api.requests[-1].header("x-coa-authorizer-context")
    assert sent.startswith("v1z.") and len(sent) <= 8192

    # Not compressible: nothing is sent, nothing is truncated.
    noise = os.urandom(9000).hex()
    iam_world.authorizer.decide = lambda event: allow(event, viewSourceNamespaces=noise)
    before = len(iam_world.iam_api.requests)
    status, _, answer = await call(iam_world, "GET", target, "Authorization: Bearer alice")
    assert (status, answer) == (403, {"message": "Authorization context too large"})
    assert len(iam_world.iam_api.requests) == before


async def test_what_reaches_the_api_is_the_forwarding_table_of_the_contract(iam_world: World) -> None:
    body = json.dumps({"query": "季度收入", "limit": 3}).encode()
    status, _, answer = await call(
        iam_world,
        "POST",
        f"/api/namespaces/{NS}/query?trace=1",
        "Authorization: Bearer alice",
        "Content-Type: application/json; charset=utf-8",
        "Accept: application/json, text/plain;q=0.5",
        "User-Agent: Mozilla/5.0 (test)",
        "X-Request-Source: web-app",
        "Cookie: session=secret-cookie",
        body=body,
    )
    assert status == 200, (answer, iam_world.iam_api.problems)
    sent = iam_world.iam_api.requests[-1]
    assert sent.method == "POST" and sent.raw_path == f"/{STAGE}/namespaces/{NS}/query?trace=1"
    assert sent.body == body  # the bytes as received; their SHA-256 was verified with the signature
    # Authorization on the way to the API is the entry's signature, never the user's value.
    assert sent.header("authorization").startswith("AWS4-HMAC-SHA256 Credential=")
    assert "Bearer alice" not in sent.header("authorization")
    assert sent.header("x-coa-user-authorization") == "Bearer alice"
    assert sent.header("x-coa-authorizer-context").startswith("v1.")
    assert sent.header("content-type") == "application/json; charset=utf-8"
    assert sent.header("accept") == "application/json, text/plain;q=0.5"
    assert sent.header("user-agent") == "Mozilla/5.0 (test)"
    assert sent.header("x-request-source") == "web-app"  # other end-to-end headers pass
    assert sent.header("cookie") is None
    assert sent.header("x-forwarded-for") == "127.0.0.1"
    signed = sent.header("authorization").split("SignedHeaders=")[1].split(",")[0].split(";")
    for name in ("host", "x-amz-date", "x-amz-security-token", "x-coa-authorizer-context", "x-coa-user-authorization"):
        assert name in signed
    assert answer["body"] == body.decode()


async def test_a_request_without_a_user_agent_gets_the_entrys_own(iam_world: World) -> None:
    status, _, _ = await call(iam_world, "GET", f"/api/namespaces/{NS}/metrics", "Authorization: Bearer alice")
    assert status == 200
    assert iam_world.iam_api.requests[-1].header("user-agent") == "coa-entry"


@pytest.mark.parametrize(
    "header",
    [
        "X-Coa-Authorizer-Context: v1.eyJwcmluY2lwYWxJZCI6ImFkbWluIn0",
        "x-coa-authorizer-context: v1.eyJwcmluY2lwYWxJZCI6ImFkbWluIn0",
        "X_Coa_Authorizer_Context: v1.eyJwcmluY2lwYWxJZCI6ImFkbWluIn0",
        "X-COA-USER-AUTHORIZATION: Bearer admin",
        "X_Coa_User_Authorization: Bearer admin",
        "x-coa-user-authorization: Bearer admin",
        "X-Forwarded-For: 198.51.100.200",
        "X_Forwarded_For: 198.51.100.200",
        "x-apigw-api-id: zzzzzzzzzz",
        "X-Amz-Security-Token: client-token",
        "X-Amz-Date: 20200101T000000Z",
        "X-Amz-Content-Sha256: UNSIGNED-PAYLOAD",
        # No client header with an AWS meaning travels next to the entry's signature.
        "X-Amz-Invocation-Type: Event",
        "X-Amz-Target: AnyService.AnyOperation",
        "x-amz-user-agent: aws-sdk-js/3.0 client-value",
        "X_Amz_Target: AnyService.AnyOperation",
        "X-Amzn-Trace-Id: Root=1-67891233-abcdef012345678912345678",
        "x-amzn-requestid: client-chosen-id",
        "x-api-key: client-api-key",
        "X_Api_Key: client-api-key",
    ],
)
async def test_a_client_cannot_inject_or_override_what_the_entry_writes(iam_world: World, header: str) -> None:
    status, _, answer = await call(
        iam_world, "GET", f"/api/namespaces/{NS}/metrics", "Authorization: Bearer alice", header
    )
    assert status == 200, (answer, iam_world.iam_api.problems)
    sent = iam_world.iam_api.requests[-1]
    name, value = header.split(": ", 1)
    for spelling, values in sent.headers.items():
        assert value not in values, f"{spelling} carries the client's value"
        assert "_" not in spelling or spelling.lower().replace("_", "-") != name.lower().replace("_", "-")
    assert len(sent.headers.get("x-coa-user-authorization", [])) == 1
    assert len(sent.headers.get("x-coa-authorizer-context", [])) == 1
    assert answer["authorizer"]["userId"] == "alice@example.com" and answer["authorization"] == "Bearer alice"
    assert sent.header("x-forwarded-for") == "127.0.0.1"


@pytest.mark.parametrize(
    "query",
    [
        "X-Amz-Signature=0123abcd",
        "limit=5&X-Amz-Security-Token=client-token",
        "x-amz-algorithm=AWS4-HMAC-SHA256&X-Amz-Credential=AKIDEXAMPLE%2F20260101%2Fcn-northwest-1%2Fexecute-api%2Faws4_request",
        "X%2DAmz%2DDate=20260101T000000Z",
        "%78-amz-expires=60",
        "X-Amz-Anything",
    ],
)
async def test_a_query_parameter_named_like_a_presigned_request_is_refused_before_anybody_is_asked(
    iam_world: World, query: str
) -> None:
    """The entry signs in headers; such a name in the query would be signed in as data and read
    by whatever comes after as a second set of credentials. No client of the API sends one."""
    status, _, answer = await call(
        iam_world, "GET", f"/api/namespaces/{NS}/metrics?{query}", "Authorization: Bearer alice"
    )
    assert (status, answer) == (400, {"message": "Bad request"})
    assert iam_world.authorizer.events == [] and iam_world.iam_api.requests == []


async def test_a_query_name_that_only_resembles_one_is_served(iam_world: World) -> None:
    status, _, answer = await call(
        iam_world, "GET", f"/api/namespaces/{NS}/metrics?x-amzing=1&amz=2&q=X-Amz-Date", "Authorization: Bearer alice"
    )
    assert status == 200 and answer["queryStringParameters"] == {"x-amzing": "1", "amz": "2", "q": "X-Amz-Date"}


async def test_the_users_authorization_and_cookie_are_not_sent_twice_or_under_another_name(iam_world: World) -> None:
    await call(
        iam_world,
        "GET",
        f"/api/namespaces/{NS}/metrics",
        "Authorization: Bearer alice",
        "Proxy-Authorization: Basic abc",
    )
    sent = iam_world.iam_api.requests[-1]
    carrying = [name for name, values in sent.headers.items() if any("Bearer alice" in value for value in values)]
    assert carrying == ["x-coa-user-authorization"]
    assert sent.header("proxy-authorization") is None


IRI = "http%3A%2F%2Fexample.org%2Fontologies%2Fsales%23Order"


@pytest.mark.parametrize(
    ("segment", "label"),
    [
        (IRI, "upper-case escapes"),
        (IRI.lower().replace("order", "Order"), "lower-case escapes stay lower-case"),
        ("https%3A%2F%2Fexample.org%2Fonto%3Bv%3D1%2Fa%2520b%3Fx%3D1%26y%3D2", "percent, semicolon, query marks"),
    ],
)
async def test_a_path_parameter_is_the_raw_segment_for_the_authorizer_the_envelope_and_the_api(
    iam_world: World, segment: str, label: str
) -> None:
    target = f"/api/namespaces/{NS}/ontologies/{segment}/download"
    status, _, answer = await call(iam_world, "GET", target, "Authorization: Bearer alice")
    assert status == 200, (label, answer, iam_world.iam_api.problems)
    event = iam_world.authorizer.events[-1]
    assert event["resource"] == "/namespaces/{namespaceId}/ontologies/{ontologyId}/download"
    assert event["pathParameters"] == {"namespaceId": NS, "ontologyId": segment}
    assert event["path"] == f"/namespaces/{NS}/ontologies/{segment}/download"
    assert event["methodArn"] == f"{ARN_PREFIX}/GET/namespaces/{NS}/ontologies/{segment}/download"
    assert iam_world.iam_api.requests[-1].raw_path == f"/{STAGE}/namespaces/{NS}/ontologies/{segment}/download"
    # The wrapper compared the envelope's route with what the gateway dispatched, byte for byte.
    assert answer["pathParameters"] == {"namespaceId": NS, "ontologyId": segment}


async def test_the_web_apps_recorded_paths_pass_authorizer_signature_and_wrapper(iam_world: World) -> None:
    from pathlib import Path

    recorded = json.loads((Path(__file__).parent / "data" / "webapp_api_paths.json").read_text())
    for entry in recorded:
        status, _, answer = await call(iam_world, entry["method"], entry["path"], "Authorization: Bearer alice")
        assert status == 200, (entry, answer, iam_world.iam_api.problems)
    assert iam_world.iam_api.problems == [] and iam_world.authorizer.problems == []


@pytest.mark.parametrize(
    ("query", "sent", "authorizer_sees"),
    [
        ("search=gross+margin", "search=gross%20margin", {"search": "gross margin"}),
        ("uri=http%3A%2F%2Fexample.org%2Fo%23X&limit=5", "uri=http%3A%2F%2Fexample.org%2Fo%23X&limit=5", None),
        ("q=a%2Bb", "q=a%2Bb", {"q": "a+b"}),  # a literal plus stays a plus
        ("b=2&a=1&a=0", "b=2&a=1&a=0", {"a": "0", "b": "2"}),  # order kept on the wire, sorted in the signature
        ("name=(x)*'!~", "name=(x)*'!~", {"name": "(x)*'!~"}),  # characters URLSearchParams leaves alone
        ("flag", "flag", {"flag": ""}),
        ("q=%E5%AD%A3%E5%BA%A6", "q=%E5%AD%A3%E5%BA%A6", {"q": "季度"}),
    ],
)
async def test_the_query_string_is_signed_in_canonical_form_whatever_its_spelling(
    iam_world: World, query: str, sent: str, authorizer_sees: dict | None
) -> None:
    status, _, answer = await call(
        iam_world, "GET", f"/api/namespaces/{NS}/metrics?{query}", "Authorization: Bearer alice"
    )
    assert status == 200, (answer, iam_world.iam_api.problems)  # the independent verifier accepted the signature
    assert iam_world.iam_api.requests[-1].raw_path == f"/{STAGE}/namespaces/{NS}/metrics?{sent}"
    if authorizer_sees is not None:
        assert iam_world.authorizer.events[-1]["queryStringParameters"] == authorizer_sees


@pytest.mark.parametrize(
    ("method", "target"),
    [
        ("GET", "/api/"),
        ("GET", "/api/nope"),
        ("GET", f"/api/namespaces/{NS}/"),
        ("HEAD", "/api/namespaces"),
        ("DELETE", "/api/namespaces"),
        ("GET", f"/api/namespaces/{NS}/metrics/a/b"),
        ("POST", "/api/health"),
    ],
)
async def test_a_request_the_api_has_no_route_for_is_404_and_nothing_is_called(
    iam_world: World, method: str, target: str
) -> None:
    status, _, raw = await raw_request(iam_world.port, request_bytes(method, target, "Authorization: Bearer alice"))
    assert status == 404
    if method != "HEAD":
        assert json.loads(raw) == {"message": "Not found"}
    assert iam_world.authorizer.events == [] and iam_world.iam_api.requests == []


async def test_the_health_probe_and_preflights_are_signed_and_forwarded_without_asking_the_authorizer(
    iam_world: World,
) -> None:
    for method, target in (("GET", "/api/health"), ("OPTIONS", f"/api/namespaces/{NS}/metrics")):
        status, _, answer = await call(iam_world, method, target, "Origin: https://203.0.113.10:8443")
        assert (status, answer) == (200, {"status": "ok", "mock": True}), iam_world.iam_api.problems
        sent = iam_world.iam_api.requests[-1]
        assert sent.header("x-coa-authorizer-context") is None and sent.header("x-coa-user-authorization") is None
        assert sent.header("authorization").startswith("AWS4-HMAC-SHA256")
    # Even with a token: these routes have no Lambda behind them and the token goes nowhere.
    await call(iam_world, "GET", "/api/health", "Authorization: Bearer alice")
    assert all(
        "Bearer alice" not in value for values in iam_world.iam_api.requests[-1].headers.values() for value in values
    )
    assert iam_world.authorizer.events == []


async def test_nothing_is_cached_every_request_asks_the_authorizer_again(iam_world: World) -> None:
    target = f"/api/namespaces/{NS}/metrics"
    for _ in range(3):
        assert (await call(iam_world, "GET", target, "Authorization: Bearer alice"))[0] == 200
    assert len(iam_world.authorizer.events) == 3
    iam_world.authorizer.decide = lambda event: {"principalId": "x", "policyDocument": {"Statement": []}}
    assert (await call(iam_world, "GET", target, "Authorization: Bearer alice"))[0] == 403  # access just revoked


async def test_a_failed_api_call_is_not_retried(iam_world: World) -> None:
    iam_world.iam_api.caller_arn = "arn:aws-cn:sts::111122223333:assumed-role/some-other-role/session"
    status, _, answer = await call(
        iam_world, "POST", f"/api/namespaces/{NS}/query", "Authorization: Bearer alice", body=b"{}"
    )
    assert (status, answer) == (403, {"message": "Forbidden"})  # the wrapper refused another caller
    assert len(iam_world.iam_api.requests) == 1


async def test_no_token_envelope_or_signature_is_logged(iam_world: World, caplog, capsys) -> None:
    import logging

    caplog.set_level(logging.DEBUG)
    token = "Bearer alice"
    await call(iam_world, "GET", f"/api/namespaces/{NS}/metrics?limit=5", f"Authorization: {token}")
    await call(iam_world, "GET", f"/api/namespaces/{NS}/metrics", "Authorization: Bearer mallory-secret-token")
    envelope = iam_world.iam_api.requests[0].header("x-coa-authorizer-context")
    signature = iam_world.iam_api.requests[0].header("authorization").split("Signature=")[1]
    captured = capsys.readouterr()
    # Everything the entry and its libraries logged. aiohttp.access is the test servers' own request log (the
    # fakes and the test harness); the entry disables that logger and writes its own access line.
    records = [record for record in caplog.records if record.name != "aiohttp.access"]
    assert any(record.name == "coa_entry.access" for record in records)
    haystack = (
        captured.out
        + captured.err
        + "".join(record.getMessage() + json.dumps(getattr(record, "fields", {}), default=str) for record in records)
    )
    for secret in ("Bearer alice", "mallory-secret-token", envelope, envelope[3:40], signature, "alice@example.com"):
        assert secret not in haystack
    assert "sub-alice" in haystack  # the subject is what identifies the user in the access log


# ── Nothing of a request body is read for a caller who has not been allowed ───────────────────────────────────


async def _answer_to_a_request_whose_body_never_arrives(world: World, head: str) -> tuple[bytes, float]:
    """Send only a request head that announces a body; return the answer and how long it took."""
    import asyncio
    import time

    reader, writer = await asyncio.open_connection("127.0.0.1", world.port)
    started = time.monotonic()
    writer.write(head.encode("latin-1"))
    await writer.drain()
    try:
        answer = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=3)
    finally:
        writer.close()
    return answer.split(b"\r\n", 1)[0], time.monotonic() - started


@pytest.mark.parametrize(
    ("head", "status", "authorizer_asked"),
    [
        # No token.
        (f"POST /api/namespaces/{NS}/query HTTP/1.1\r\nHost: x\r\nContent-Length: 5000000\r\n\r\n", b"401", False),
        (f"POST /api/namespaces/{NS}/query HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n", b"401", False),
        # A token the authorizer refuses.
        (
            f"POST /api/namespaces/{NS}/query HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer mallory\r\n"
            "Content-Length: 5000000\r\n\r\n",
            b"403",
            True,
        ),
        (
            f"POST /api/namespaces/{NS}/query HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer mallory\r\n"
            "Transfer-Encoding: chunked\r\n\r\n",
            b"403",
            True,
        ),
        # No such route, or not with this method.
        (
            "POST /api/nope HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer alice\r\nContent-Length: 5000000\r\n\r\n",
            b"404",
            False,
        ),
        (
            "PUT /api/namespaces HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer alice\r\n"
            "Transfer-Encoding: chunked\r\n\r\n",
            b"404",
            False,
        ),
        # A declared length over the limit, even from a user who would be allowed.
        (
            f"POST /api/namespaces/{NS}/query HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer alice\r\n"
            "Content-Length: 10485761\r\n\r\n",
            b"413",
            False,
        ),
        # A header that is too long.
        (
            f"POST /api/namespaces/{NS}/query HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {'a' * 8200}\r\n"
            "Content-Length: 5000000\r\n\r\n",
            b"431",
            False,
        ),
        # Routes served to anybody carry no body at all.
        (f"OPTIONS /api/namespaces/{NS}/metrics HTTP/1.1\r\nHost: x\r\nContent-Length: 5000000\r\n\r\n", b"400", False),
        ("GET /api/health HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n", b"400", False),
    ],
    ids=[
        "no-token",
        "no-token-chunked",
        "denied",
        "denied-chunked",
        "no-route",
        "no-method",
        "too-large",
        "long-header",
        "preflight-with-body",
        "health-with-body",
    ],
)
async def test_every_refusal_is_answered_from_the_request_head_before_any_body_is_read(
    iam_world: World, head: str, status: bytes, authorizer_asked: bool
) -> None:
    """The body never arrives in this test: an answer at all proves the entry did not wait for it, i.e. an
    unauthenticated client cannot make the entry buffer a body."""
    answer, seconds = await _answer_to_a_request_whose_body_never_arrives(iam_world, head)
    assert answer.split(b" ")[1] == status and seconds < 2
    assert bool(iam_world.authorizer.events) == authorizer_asked
    assert iam_world.iam_api.requests == []


async def test_the_body_of_an_allowed_request_is_read_after_the_authorizer_has_answered(iam_world: World) -> None:
    import asyncio

    asked = asyncio.Event()
    decide = iam_world.authorizer.decide

    def watching(event):
        asked.set()
        return decide(event)

    iam_world.authorizer.decide = watching
    reader, writer = await asyncio.open_connection("127.0.0.1", iam_world.port)
    body = b'{"query": "revenue"}'
    writer.write(
        f"POST /api/namespaces/{NS}/query HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer alice\r\n"
        f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
    )
    await asyncio.wait_for(asked.wait(), timeout=3)  # asked although not one byte of the body has been sent
    assert iam_world.iam_api.requests == []
    writer.write(body)
    answer = await asyncio.wait_for(reader.read(), timeout=5)
    assert answer.startswith(b"HTTP/1.1 200 ")
    assert iam_world.iam_api.requests[-1].body == body
    writer.close()


# ── Authorized users share one budget for bodies held in memory ───────────────────────────────────────────────


def ONE_CALLER_MAY_FILL_IT(name: str, budget: int) -> dict[str, str]:  # noqa: N802 - reads as a setting
    """Shares above the budget: for the tests of the budget itself, which use one user and one address."""
    share = str(budget * 10)
    return {f"ENTRY_{name}_BODY_USER_SHARE_BYTES": share, f"ENTRY_{name}_BODY_ADDRESS_SHARE_BYTES": share}


async def test_bodies_of_authorized_requests_in_flight_cannot_exceed_the_budget(
    moto_aws: None, make_world, caplog
) -> None:
    """A body is held whole while its call is signed and sent, and an authorized request is never evicted. The
    budget is what keeps any number of large uploads from taking the task's memory."""
    import asyncio

    world = await make_world(
        iam=True,
        env={
            "ENTRY_MAX_API_BODY_BYTES": "1000",
            "ENTRY_API_BODY_BUDGET_BYTES": "2500",
            **ONE_CALLER_MAY_FILL_IT("API", 2500),
        },
    )
    world.iam_api.delay_seconds = 1.0
    target = f"/api/namespaces/{NS}/query"
    body = b"x" * 1000

    async def post(*extra: str, payload: bytes = body):
        return await call(world, "POST", target, "Authorization: Bearer alice", *extra, body=payload)

    first, second = asyncio.create_task(post()), asyncio.create_task(post())
    await asyncio.sleep(0.4)  # both are waiting for the API: 2000 of 2500 bytes set aside
    status, headers, answer = await post()
    # "Busy, retry" - told apart from an outage by the code and Retry-After, and counted in the log.
    assert (status, answer) == (503, {"message": "The API is busy. Try again shortly.", "code": "EntryBusy"})
    assert headers["retry-after"] == "2"
    (event,) = [record for record in caplog.records if record.getMessage() == "body_budget_exhausted"]
    assert event.levelname == "WARNING"
    assert event.fields == {
        "budget": "api",
        "limit_bytes": 2500,
        "held_bytes": 2000,
        "asked_bytes": 1000,
        "callers": 1,
        "refused_since_start": 1,
    }
    # A body that fits what is left - to the byte - is served, and so is a request without a body.
    assert (await post(payload=b"y" * 501))[0] == 503
    assert (await post(payload=b"y" * 500))[0] == 200
    assert (await call(world, "GET", f"/api/namespaces/{NS}/metrics", "Authorization: Bearer alice"))[0] == 200
    assert (await first)[0] == 200 and (await second)[0] == 200
    # Everything is given back: three at once fit again...
    assert (await post())[0] == 200
    # ...and a refused or failed request gives its share back too.
    world.iam_api.delay_seconds = 0
    for _ in range(5):
        assert (await post(payload=b"z" * 1001))[0] == 413
    assert [(await post())[0] for _ in range(3)] == [200, 200, 200]


async def test_a_chunked_body_sets_aside_the_whole_per_request_limit(moto_aws: None, make_world) -> None:
    import asyncio

    world = await make_world(
        iam=True,
        env={
            "ENTRY_MAX_API_BODY_BYTES": "1000",
            "ENTRY_API_BODY_BUDGET_BYTES": "1500",
            **ONE_CALLER_MAY_FILL_IT("API", 1500),
        },
    )
    reader, writer = await asyncio.open_connection("127.0.0.1", world.port)
    writer.write(
        f"POST /api/namespaces/{NS}/query HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer alice\r\n"
        "Transfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n".encode()
    )
    await writer.drain()
    await asyncio.sleep(0.3)  # allowed, and still uploading: its length is unknown, so 1000 bytes are set aside
    status, _, _ = await call(
        world, "POST", f"/api/namespaces/{NS}/query", "Authorization: Bearer alice", body=b"x" * 600
    )
    assert status == 503
    writer.write(b"0\r\n\r\n")
    assert (await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)).startswith(b"HTTP/1.1 200 ")
    writer.close()
    status, _, _ = await call(
        world, "POST", f"/api/namespaces/{NS}/query", "Authorization: Bearer alice", body=b"x" * 600
    )
    assert status == 200


def test_the_budget_cannot_be_smaller_than_one_request_body() -> None:
    from coa_entry.config import ConfigError, load_config

    base = {
        "ENTRY_PUBLIC_ORIGIN": "https://203.0.113.10:8443",
        "AWS_REGION": "cn-northwest-1",
        "ENTRY_ALLOW_PLAINTEXT": "true",
    }
    config = load_config(base)
    assert (config.api_body_budget_bytes, config.max_api_body_bytes) == (256 * 1024 * 1024, 10 * 1024 * 1024)
    with pytest.raises(ConfigError, match="ENTRY_API_BODY_BUDGET_BYTES"):
        load_config({**base, "ENTRY_API_BODY_BUDGET_BYTES": str(10 * 1024 * 1024 - 1)})


# ── ...and no one caller can take the budget from the others ─────────────────────────────────────────────────

MIB = 1024 * 1024
QUERY = f"/api/namespaces/{NS}/query"


async def _park(world: World, token: str, declared: int | None, source: str = "127.0.0.1"):
    """An authorized upload that is hardly sent: its head, one byte of body, and then a trickle or nothing."""
    import asyncio

    reader, writer = await asyncio.open_connection("127.0.0.1", world.port, local_addr=(source, 0))
    length = f"Content-Length: {declared}" if declared is not None else "Transfer-Encoding: chunked"
    writer.write(f"POST {QUERY} HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {token}\r\n{length}\r\n\r\n".encode())
    writer.write(b"x" if declared is not None else b"1\r\nx\r\n")
    await writer.drain()
    return reader, writer


async def _status_of(reader, timeout: float = 0.5) -> int | None:
    """The status the entry has answered on a parked connection, or ``None`` if it is still waiting for the body."""
    import asyncio

    try:
        line = await asyncio.wait_for(reader.readline(), timeout)
    except TimeoutError:
        return None
    return int(line.split()[1]) if line else 0


async def _post_from(world: World, token: str, source: str, body: bytes = b'{"a":1}') -> tuple[int, dict, object]:
    status, headers, raw = await raw_request(
        world.port, request_bytes("POST", QUERY, f"Authorization: Bearer {token}", body=body), source=source
    )
    return status, headers, json.loads(raw)


@pytest.mark.parametrize("chunked", [False, True], ids=["declared lengths", "chunked"])
async def test_one_user_cannot_stop_everybody_elses_writes(moto_aws: None, make_world, caplog, chunked: bool) -> None:
    """Default sizes: one signed-in user opens 26 uploads that declare the whole
    256 MiB budget between them (or are chunked, 10 MiB set aside each) and sends them a byte at a time. Without
    the shares every other user's write is answered 503 for as long as that goes on."""
    import asyncio

    world = await make_world(iam=True)
    sizes = [None if chunked else 10 * MIB] * 26  # 260 MiB set aside if nothing stopped him
    parked = [await _park(world, "bob", size, source="127.0.3.1") for size in sizes]
    answers = [await _status_of(reader) for reader, _ in parked]
    # Four uploads of the per-request limit are bob's share (40 MiB); the rest are refused - for him. (Which
    # four is the order in which the authorizer answered, not the order of the connections.)
    assert sorted(answers, key=str) == [429] * 22 + [None] * 4
    holding = [connection for connection, answer in zip(parked, answers, strict=True) if answer is None]
    assert world.api_body_budget.held_bytes == 40 * MIB
    events = [record for record in caplog.records if record.getMessage() == "body_share_exhausted"]
    assert len(events) == 22 and events[0].fields == {
        "budget": "api",
        "scope": "user",
        "share_bytes": 40 * MIB,
        "held_bytes": 40 * MIB,
        "asked_bytes": 10 * MIB,
        "refused_since_start": 1,
    }
    assert not [record for record in caplog.records if record.getMessage() == "body_budget_exhausted"]

    async def trickle() -> None:
        while True:
            await asyncio.sleep(0.2)
            for _, writer in holding:
                writer.write(b"1\r\nx\r\n" if chunked else b"x")

    trickling = asyncio.create_task(trickle())
    try:
        # A bystander - another user, another address - writes throughout, and so does one behind bob's address.
        for _ in range(10):
            assert (await _post_from(world, "alice", "127.0.3.2"))[0] == 200
            assert (await _post_from(world, "alice", "127.0.3.1"))[0] == 200
            await asyncio.sleep(0.1)
        # Bob himself is told to wait, whichever address he comes from, with an answer that says it is him.
        status, headers, answer = await _post_from(world, "bob", "127.0.3.9", body=b"x" * (MIB + 1))
        assert status == 429 and headers["retry-after"] == "2"
        assert answer == {
            "message": "Too many request bodies in progress for this user or address. "
            "Wait for them to finish and try again.",
            "code": "EntryCallerBusy",
        }
        # ...but only for what does not fit his share: he has nothing left, so even seven bytes wait.
        assert (await _post_from(world, "bob", "127.0.3.9"))[0] == 429
        # Requests without a body are nobody's concern here.
        assert (await call(world, "GET", f"/api/namespaces/{NS}/metrics", "Authorization: Bearer bob"))[0] == 200
    finally:
        trickling.cancel()
        for _, writer in parked:
            writer.close()
    await asyncio.sleep(0.3)
    assert world.api_body_budget.held_bytes == 0  # everything came back when he went away
    assert (await _post_from(world, "bob", "127.0.3.9"))[0] == 200


async def test_an_address_has_a_share_too_twice_a_users(moto_aws: None, make_world, caplog) -> None:
    """Many accounts behind one address are bounded as one address; the same accounts elsewhere are not."""
    import asyncio

    world = await make_world(
        iam=True,
        env={
            "ENTRY_MAX_API_BODY_BYTES": "1000",
            "ENTRY_API_BODY_USER_SHARE_BYTES": "2000",
            "ENTRY_API_BODY_ADDRESS_SHARE_BYTES": "4000",
            "ENTRY_API_BODY_BUDGET_BYTES": "100000",
        },
    )
    world.authorizer.decide = lambda event: allow(event, sub="sub-" + event["headers"]["Authorization"][7:])
    parked = [await _park(world, user, 1000, source="127.0.3.1") for user in ("u1", "u1", "u2", "u2")]
    assert [await _status_of(reader, 0.2) for reader, _ in parked] == [None] * 4
    # The address holds 4000 of its 4000: a third user behind it waits; the same user from elsewhere does not.
    assert (await _post_from(world, "u3", "127.0.3.1"))[0] == 429
    assert (await _post_from(world, "u3", "127.0.3.2"))[0] == 200
    (event,) = [record for record in caplog.records if record.getMessage() == "body_share_exhausted"]
    assert (event.fields["scope"], event.fields["share_bytes"], event.fields["held_bytes"]) == ("address", 4000, 4000)
    for _, writer in parked:
        writer.close()
    await asyncio.sleep(0.3)
    assert (await _post_from(world, "u3", "127.0.3.1"))[0] == 200  # the address's share came back with them
    budget = world.api_body_budget
    assert (budget.held_bytes, dict(budget._by_user), dict(budget._by_address)) == (0, {}, {})  # noqa: SLF001


async def test_a_route_whose_operation_takes_no_body_does_not_accept_one(moto_aws: None, make_world) -> None:
    """Every signed-in user may list namespaces. A body on that GET would be read and held (up to 10 MiB), a
    cheap way to take the budget from everybody else. The API model gives no GET or DELETE a body; POST without
    one in the model still takes one, because clients send ``{}`` there."""
    world = await make_world(iam=True)
    for method, target in (
        ("GET", "/api/namespaces"),
        ("GET", f"/api/namespaces/{NS}/metrics"),
        ("DELETE", f"/api/namespaces/{NS}/metrics/m1"),
    ):
        status, _, answer = await call(world, method, target, "Authorization: Bearer alice", body=b"x")
        assert (status, answer) == (400, {"message": "Bad request"}), (method, target)
        reader, writer = await _raw_head(world, method, target, "Transfer-Encoding: chunked")
        assert (await reader.readline()).startswith(b"HTTP/1.1 400 ")  # with only the head sent
        writer.close()
        assert (await call(world, method, target, "Authorization: Bearer alice"))[0] == 200
    assert world.api_body_budget.held_bytes == 0 and len(world.iam_api.requests) == 3
    # Not an answer to somebody the authorizer refuses: they learn nothing about the route from it.
    status, _, _ = await call(world, "GET", "/api/namespaces", "Authorization: Bearer mallory", body=b"x")
    assert status == 403
    # An operation without input in the model, called the way the web app calls it.
    cancel = f"/api/namespaces/{NS}/proposals/p-1/cancel"
    assert (await call(world, "POST", cancel, "Authorization: Bearer alice", body=b"{}"))[0] == 200


async def _raw_head(world: World, method: str, target: str, *headers: str):
    import asyncio

    reader, writer = await asyncio.open_connection("127.0.0.1", world.port)
    lines = [f"{method} {target} HTTP/1.1", "Host: x", "Authorization: Bearer alice", *headers, "", ""]
    writer.write("\r\n".join(lines).encode())
    await writer.drain()
    return reader, writer


def test_the_table_says_which_operations_have_a_request_body() -> None:
    from coa_entry.api_routes import ApiRouteTable

    table = ApiRouteTable.load()
    takes = {
        (route.method, route.resource): route.takes_body
        for route in map(lambda r: table.match(*_sample(r)), table.routes)
    }
    assert not any(takes[route] for route in takes if route[0] in ("GET", "DELETE"))
    assert all(takes[route] for route in takes if route[0] in ("POST", "PUT", "PATCH", "OPTIONS"))
    # The rule is the model's, not the method's: a GET the model gave a body would take one.
    modelled = ApiRouteTable([("GET", "/search")], [("GET", "/search")])
    assert (
        modelled.match("GET", "/search").takes_body and not ApiRouteTable([("GET", "/x")]).match("GET", "/x").takes_body
    )


def _sample(route: tuple[str, str]) -> tuple[str, str]:
    import re

    return route[0], re.sub(r"\{[^}]+\}", "v", route[1])


def test_shares_must_lie_between_one_body_and_the_budget() -> None:
    from coa_entry.config import ConfigError, load_config

    base = {
        "ENTRY_PUBLIC_ORIGIN": "https://203.0.113.10:8443",
        "AWS_REGION": "cn-northwest-1",
        "ENTRY_ALLOW_PLAINTEXT": "true",
    }
    config = load_config(base)
    assert (config.api_body_user_share_bytes, config.api_body_address_share_bytes) == (40 * MIB, 80 * MIB)
    assert (config.agentcore_body_user_share_bytes, config.agentcore_body_address_share_bytes) == (4 * MIB, 8 * MIB)
    for name, one_body in (("API", 10 * MIB), ("AGENTCORE", MIB)):
        for bad in (
            {f"ENTRY_{name}_BODY_USER_SHARE_BYTES": str(one_body - 1)},  # a single request would never fit
            {f"ENTRY_{name}_BODY_ADDRESS_SHARE_BYTES": str(one_body)},  # below the user's share
        ):
            with pytest.raises(ConfigError, match=f"ENTRY_{name}_BODY_USER_SHARE_BYTES"):
                load_config({**base, **bad})


# ── The Authorization value as it travels, and what a failed call leaves behind ──────────────────────────────


async def test_of_two_authorization_headers_the_authorizer_and_the_handler_get_the_same_one(iam_world: World) -> None:
    """The token half of the confused-deputy rule: who the authorizer allowed is who the handler is told."""
    status, _, answer = await call(
        iam_world, "GET", f"/api/namespaces/{NS}/metrics", "Authorization: Bearer alice", "Authorization: Bearer bob"
    )
    assert status == 200
    (event,) = iam_world.authorizer.events
    assert event["headers"] == {"Authorization": "Bearer alice"}
    assert answer["authorization"] == "Bearer alice" and answer["authorizer"]["sub"] == "sub-alice"
    assert iam_world.iam_api.requests[-1].headers["x-coa-user-authorization"] == ["Bearer alice"]


def test_the_authorizer_is_given_the_authorization_value_verbatim() -> None:
    from coa_entry.authorizer import AuthorizerQuestion, authorizer_event

    question = AuthorizerQuestion(http_method="GET", resource="/x", path="/x", path_parameters={})
    for value in ("Bearer alice", " Bearer  alice ", "bearer\talice", "Basic dXNlcjpwYXNz"):
        assert authorizer_event(question, arn="arn", authorization=value)["headers"] == {"Authorization": value}


async def test_a_call_that_fails_is_not_sent_again(moto_aws: None, make_world) -> None:
    """A write must not be repeated behind the user's back: one attempt, then the failure is the answer."""
    import socket

    with socket.socket() as probe:  # a port nobody listens on
        probe.bind(("127.0.0.1", 0))
        closed = probe.getsockname()[1]
    world = await make_world(iam=True, env={"ENTRY_API_CONNECT_URL": f"http://127.0.0.1:{closed}"})
    status, _, answer = await call(
        world, "POST", f"/api/namespaces/{NS}/query", "Authorization: Bearer alice", body=b'{"a":1}'
    )
    assert (status, answer) == (502, {"message": "The API could not be reached."})
    assert len(world.authorizer.events) == 1
    assert world.api_body_budget.held_bytes == 0


async def test_the_payload_of_a_failed_invocation_is_in_no_log_field(iam_world: World, caplog) -> None:
    """A function error's payload quotes the event, and the event holds the user's token."""
    iam_world.authorizer.function_error = True
    status, _, _ = await call(iam_world, "GET", f"/api/namespaces/{NS}/metrics", "Authorization: Bearer alice")
    assert status == 500
    records = [record for record in caplog.records if record.name.startswith("coa_entry")]
    assert any(record.getMessage() == "authorizer_invocation_failed" for record in records)
    logged = "".join(record.getMessage() + json.dumps(getattr(record, "fields", {}), default=str) for record in records)
    assert "boom while handling" not in logged and "Bearer alice" not in logged and "errorMessage" not in logged


async def test_a_literal_route_that_leads_nowhere_falls_back_to_the_parameter_route(iam_world: World) -> None:
    """An ontology whose id is ``upload-url``, a proposal called ``reject``: the literal sibling matches the
    segment but has nothing below it, so the entry takes the parameter route (39 template pairs differ this
    way). This is the entry's and the fake's rule; whether API Gateway resolves it the same way is a check for
    the deployment (entry.md section 14.9) - if it does not, such a request gets the gateway's 403 after the
    authorizer said yes, and no handler runs."""
    for target, resource, parameters in (
        (
            f"/api/namespaces/{NS}/ontologies/upload-url/download",
            "/namespaces/{namespaceId}/ontologies/{ontologyId}/download",
            {"namespaceId": NS, "ontologyId": "upload-url"},
        ),
        (
            f"/api/namespaces/{NS}/proposals/reject/accept",
            "/namespaces/{namespaceId}/proposals/{proposalId}/accept",
            {"namespaceId": NS, "proposalId": "reject"},
        ),
    ):
        method = "GET" if target.endswith("download") else "POST"
        status, _, answer = await call(iam_world, method, target, "Authorization: Bearer alice")
        assert status == 200, (target, answer)
        assert (answer["resource"], answer["pathParameters"]) == (resource, parameters)
        assert iam_world.authorizer.events[-1]["resource"] == resource


# ── A client that goes away: writes are carried through, and nothing is logged as a 500 ─────────────────────

APPROVE = f"/api/namespaces/{NS}/sources/s-1/approve"


async def _send_and_leave(world: World, request: bytes, after: float = 0.1) -> None:
    """Send ``request`` and drop the connection ``after`` seconds later without reading an answer."""
    import asyncio

    _, writer = await asyncio.open_connection("127.0.0.1", world.port)
    writer.write(request)
    await writer.drain()
    await asyncio.sleep(after)
    writer.transport.abort()


@pytest.fixture(autouse=True)
def _info_lines_are_captured(caplog) -> None:
    """The access line and the entry's own events are INFO; pytest captures WARNING and above by default."""
    import logging

    caplog.set_level(logging.INFO, logger="coa_entry")


def _lines(caplog, event: str) -> list[dict]:
    return [record.fields for record in caplog.records if record.getMessage() == event]


async def _until(condition, timeout: float = 5.0) -> None:
    import asyncio

    deadline = asyncio.get_running_loop().time() + timeout
    while not condition() and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.02)
    assert condition()


async def test_a_write_whose_client_leaves_while_the_authorizer_is_asked_still_reaches_the_api(
    moto_aws: None, make_world, caplog
) -> None:
    """A click on "Approve source": the page changes at once and the browser drops the request during the
    authorizer's round trip. The authorizer allows it, so the API must still see it."""
    world = await make_world(iam=True, guarded=True)
    world.authorizer.delay_seconds = 0.4
    await _send_and_leave(world, request_bytes("POST", APPROVE, "Authorization: Bearer alice"))
    await _until(lambda: _lines(caplog, "write_finished_without_client"))

    (sent,) = world.iam_api.requests
    assert (sent.method, sent.raw_path) == ("POST", f"/{STAGE}/namespaces/{NS}/sources/s-1/approve")
    (access,) = [line for line in _lines(caplog, "request") if line["path"] == APPROVE]
    assert (access["status"], access["client_closed"], access["carried"]) == (499, True, True)
    (finished,) = _lines(caplog, "write_finished_without_client")
    assert finished == {
        "request_id": access["request_id"],
        "api_resource": "/namespaces/{namespaceId}/sources/{sourceId}/approve",
        "user": "sub-alice",
        "authorizer": "allow",
        "upstream_status": 200,
        "method": "POST",
        "forwarded": True,
        "after_client_left_ms": finished["after_client_left_ms"],
    }
    assert not [record for record in caplog.records if record.levelname == "ERROR"]


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
async def test_every_writing_method_is_carried_through_with_its_body_whole(
    moto_aws: None, make_world, caplog, method: str
) -> None:
    world = await make_world(iam=True, guarded=True)
    world.authorizer.delay_seconds = 0.3
    world.iam_api.delay_seconds = 0.3  # ...and the client is long gone when the API answers
    target, body = {
        "POST": (f"/api/namespaces/{NS}/query", b'{"question":"revenue by region"}'),
        "PUT": (f"/api/namespaces/{NS}/metrics/m1", b'{"name":"m1"}'),
        "PATCH": (f"/api/namespaces/{NS}/status", b'{"status":"ACTIVE"}'),
        "DELETE": (f"/api/namespaces/{NS}/metrics/m1", b""),
    }[method]
    await _send_and_leave(world, request_bytes(method, target, "Authorization: Bearer alice", body=body))
    await _until(lambda: _lines(caplog, "write_finished_without_client"))
    (sent,) = world.iam_api.requests
    assert (sent.method, sent.body) == (method, body)
    (finished,) = _lines(caplog, "write_finished_without_client")
    assert (finished["forwarded"], finished["upstream_status"]) == (True, 200)
    assert world.api_body_budget.held_bytes == 0  # what the body had set aside came back


async def test_a_read_whose_client_leaves_is_dropped_and_logged_as_closed_by_the_client_not_as_a_500(
    moto_aws: None, make_world, caplog
) -> None:
    import asyncio

    world = await make_world(iam=True, guarded=True)
    world.authorizer.delay_seconds = 0.4
    target = f"/api/namespaces/{NS}/metrics"
    await _send_and_leave(world, request_bytes("GET", target, "Authorization: Bearer alice"))
    await _until(lambda: [line for line in _lines(caplog, "request") if line["path"] == target])
    await asyncio.sleep(0.6)
    (access,) = [line for line in _lines(caplog, "request") if line["path"] == target]
    assert (access["status"], access["client_closed"]) == (499, True)
    assert "carried" not in access
    assert world.iam_api.requests == [] and not _lines(caplog, "write_finished_without_client")
    assert not [line for line in _lines(caplog, "request") if line["status"] == 500]


async def test_a_write_whose_body_had_not_arrived_when_the_client_left_is_not_forwarded(
    moto_aws: None, make_world, caplog
) -> None:
    world = await make_world(iam=True, guarded=True)
    world.authorizer.delay_seconds = 0.3
    head = (
        f"POST /api/namespaces/{NS}/query HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer alice\r\n"
        "Content-Length: 1000\r\n\r\n"
    )
    await _send_and_leave(world, head.encode() + b'{"question":"half a bo')
    await _until(lambda: _lines(caplog, "write_finished_without_client"), timeout=3.0)  # at once, not after 120 s
    (finished,) = _lines(caplog, "write_finished_without_client")
    assert finished["forwarded"] is False and "upstream_status" not in finished and finished["ended"]
    assert world.iam_api.requests == [] and world.api_body_budget.held_bytes == 0


async def test_a_write_the_authorizer_refuses_is_not_forwarded_whether_or_not_its_client_stayed(
    moto_aws: None, make_world, caplog
) -> None:
    world = await make_world(iam=True, guarded=True)
    world.authorizer.delay_seconds = 0.3
    await _send_and_leave(world, request_bytes("POST", APPROVE, "Authorization: Bearer mallory"))
    await _send_and_leave(world, request_bytes("POST", APPROVE))  # no token at all: answered before it left
    await _until(lambda: _lines(caplog, "write_finished_without_client"))
    (finished,) = _lines(caplog, "write_finished_without_client")
    assert (finished["forwarded"], finished["authorizer"], finished["ended"]) == (False, "deny", "refused 403")
    assert world.iam_api.requests == []


async def test_writes_going_on_without_their_client_are_bounded_in_total_and_per_address(
    moto_aws: None, make_world, caplog
) -> None:
    """Such a request holds no connection, so the connection caps do not count it. Beyond the bound a write is
    dropped with its client."""
    import asyncio

    world = await make_world(
        iam=True, guarded=True, env={"ENTRY_API_DETACHED_WRITES": "3", "ENTRY_API_DETACHED_WRITES_PER_ADDRESS": "2"}
    )
    world.authorizer.delay_seconds = 0.8

    async def leave_from(source: str) -> None:
        _, writer = await asyncio.open_connection("127.0.0.1", world.port, local_addr=(source, 0))
        writer.write(request_bytes("POST", APPROVE, "Authorization: Bearer alice"))
        await writer.drain()
        await asyncio.sleep(0.1)
        writer.transport.abort()
        await asyncio.sleep(0.05)

    for source in ("127.0.3.1", "127.0.3.1", "127.0.3.1", "127.0.3.2", "127.0.3.3"):
        await leave_from(source)
    await _until(lambda: len(_lines(caplog, "write_finished_without_client")) == 3)
    await asyncio.sleep(0.3)
    carried = [line.get("carried") for line in _lines(caplog, "request") if line["path"] == APPROVE]
    #          two of the first address, not its third; one more address; then the total is reached
    assert carried == [True, True, False, True, False]
    assert len(world.iam_api.requests) == 3 and len(_lines(caplog, "write_finished_without_client")) == 3
    assert all(line["status"] == 499 for line in _lines(caplog, "request") if line["path"] == APPROVE)
    # They ended: there is room again.
    await leave_from("127.0.3.1")
    await _until(lambda: len(world.iam_api.requests) == 4)


async def test_a_write_whose_client_stays_is_answered_as_ever(moto_aws: None, make_world, caplog) -> None:
    world = await make_world(iam=True, guarded=True)
    status, _, answer = await call(world, "POST", APPROVE, "Authorization: Bearer alice")
    assert status == 200 and answer["httpMethod"] == "POST"
    (access,) = [line for line in _lines(caplog, "request") if line["path"] == APPROVE]
    assert access["status"] == 200 and "client_closed" not in access and "carried" not in access
    assert not _lines(caplog, "write_finished_without_client")


async def test_a_chunked_body_that_had_arrived_whole_is_carried_through_too(moto_aws: None, make_world, caplog) -> None:
    world = await make_world(iam=True, guarded=True)
    world.authorizer.delay_seconds = 0.3
    head = (
        f"POST /api/namespaces/{NS}/query HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer alice\r\n"
        "Transfer-Encoding: chunked\r\n\r\n"
    )
    await _send_and_leave(world, head.encode() + b'5\r\n{"a":\r\n2\r\n1}\r\n0\r\n\r\n')
    await _until(lambda: _lines(caplog, "write_finished_without_client"))
    (sent,) = world.iam_api.requests
    assert sent.body == b'{"a":1}' and world.api_body_budget.held_bytes == 0


async def test_a_body_taken_early_is_still_refused_where_it_would_have_been(moto_aws: None, make_world) -> None:
    """Taking a body that has already arrived changes when it is read, not what is allowed."""
    world = await make_world(iam=True, guarded=True, env={"ENTRY_MAX_API_BODY_BYTES": "1000"})
    post = f"/api/namespaces/{NS}/query"
    # Not authorized: nothing is forwarded, and the answer is the authorizer's.
    assert (await call(world, "POST", post, "Authorization: Bearer mallory", body=b"x" * 10))[0] == 403
    assert (await call(world, "POST", post, body=b"x" * 10))[0] == 401
    # Over the limit, declared: refused from the head.
    assert (await call(world, "POST", post, "Authorization: Bearer alice", body=b"x" * 1001))[0] == 413
    # A body on a DELETE: none is taken.
    delete = f"/api/namespaces/{NS}/metrics/m1"
    assert (await call(world, "DELETE", delete, "Authorization: Bearer alice", body=b"x"))[0] == 400
    # At the limit: served, and the budget is whole again.
    status, _, answer = await call(world, "POST", post, "Authorization: Bearer alice", body=b"x" * 1000)
    assert status == 200 and answer["body"] == "x" * 1000
    assert world.iam_api.requests[-1].body == b"x" * 1000 and len(world.iam_api.requests) == 1
    assert world.api_body_budget.held_bytes == 0


async def test_no_route_logs_a_client_that_went_away_as_a_server_error(moto_aws: None, make_world, caplog) -> None:
    """On every route the access log writes a cancelled handler down as 499, never as 500. What the
    routes DO when the client leaves is to stop: a stream, a download, a sign-in request."""
    import asyncio

    from coa_common import download_tickets

    from .conftest import DOWNLOAD_BUCKETS

    world = await make_world(
        iam=True, guarded=True, site={"index.html": b"x", "downloads/big.bin": b"\0" * (32 * 1024 * 1024)}
    )
    bucket = DOWNLOAD_BUCKETS["ontology"]
    key = f"proposals/{NS}/p-1/latest/ontology.ttl"
    world.s3.put_object(Bucket=bucket, Key=key, Body=b"\0" * (32 * 1024 * 1024), ContentType="text/turtle")
    reference = download_tickets.mint_download_ticket(
        world.s3,
        bucket=bucket,
        store="ontology",
        key=key,
        authz=download_tickets.proposal_authz(NS, "p-1"),
        expires_in=600,
    )
    aborted = {
        "/idp/realms/platform/slow": request_bytes("POST", "/idp/realms/platform/slow", body=b"a=b"),
        "/downloads/big.bin": request_bytes("GET", "/downloads/big.bin"),
        "/files/<ticket>": request_bytes("GET", reference, "Authorization: Bearer alice"),
        "/agentcore/serve/": request_bytes(
            "POST", "/agentcore/serve/", "Authorization: Bearer not-a-token", body=b"{}"
        ),
    }
    for request in aborted.values():
        await _send_and_leave(world, request, after=0.3)
    await asyncio.sleep(0.5)
    statuses = {line["path"]: line["status"] for line in _lines(caplog, "request")}
    assert set(statuses) == set(aborted)
    assert statuses["/idp/realms/platform/slow"] == 499  # the provider had not answered: cancelled
    assert statuses["/agentcore/serve/"] == 401  # answered before the client left: logged as answered
    assert 500 not in statuses.values() and all(status in (200, 401, 499) for status in statuses.values()), statuses


# ── When the entry stops with writes still going on without their client ───────────────────────────────────


async def test_a_carried_write_is_given_time_to_finish_when_the_entry_stops(moto_aws: None, make_world, caplog) -> None:
    """Every deployment replaces the one task. Without the wait the outgoing session would be closed under a
    write still waiting for the authorizer, and the write lost."""
    import asyncio

    world = await make_world(iam=True, guarded=True)
    world.authorizer.delay_seconds = 0.6
    world.iam_api.delay_seconds = 0.3
    await _send_and_leave(world, request_bytes("POST", APPROVE, "Authorization: Bearer alice"))
    await asyncio.sleep(0.1)
    assert world.iam_api.requests == []  # still at the authorizer
    await world.stop()  # as at SIGTERM: listener, shutdown, cleanup
    (sent,) = world.iam_api.requests
    assert sent.method == "POST"
    (finished,) = _lines(caplog, "write_finished_without_client")
    assert (finished["forwarded"], finished["upstream_status"]) == (True, 200)
    assert _lines(caplog, "writes_without_client_at_stop") == [{"finished": 1, "cancelled": 0, "waited_seconds": 5.0}]


async def test_the_wait_at_stop_is_bounded_and_what_did_not_finish_is_said_to_be_cancelled(
    moto_aws: None, make_world, caplog
) -> None:
    import asyncio

    world = await make_world(iam=True, guarded=True, env={"ENTRY_API_DETACHED_DRAIN_SECONDS": "0.3"})
    world.authorizer.delay_seconds = 5
    await _send_and_leave(world, request_bytes("POST", APPROVE, "Authorization: Bearer alice"))
    began = asyncio.get_running_loop().time()
    await world.stop()
    assert asyncio.get_running_loop().time() - began < 3  # not the authorizer's five seconds
    (finished,) = _lines(caplog, "write_finished_without_client")
    assert (finished["forwarded"], finished["ended"]) == (False, "cancelled")
    assert world.iam_api.requests == []
    assert _lines(caplog, "writes_without_client_at_stop") == [{"finished": 0, "cancelled": 1, "waited_seconds": 0.3}]
    # Both counts are back to nothing, and nothing is carried after the stop: it could not complete.
    from coa_entry.app import AUTHORIZED_API_KEY

    api = world.app[AUTHORIZED_API_KEY]
    assert not api._detached and not api._detached_by_address  # noqa: SLF001

    class Request(dict):
        remote = "198.51.100.7"
        method = "POST"

    request = Request()
    work = asyncio.get_running_loop().create_future()
    assert api._detach(request, work) is False  # noqa: SLF001
    state = next(iter(request.values()))
    assert (state["carried"], state["refused"]) == (False, "the entry is stopping")
    work.cancel()


async def test_stopping_with_nothing_going_on_waits_for_nothing(moto_aws: None, make_world, caplog) -> None:
    import asyncio

    world = await make_world(iam=True, guarded=True)
    began = asyncio.get_running_loop().time()
    await world.stop()
    assert asyncio.get_running_loop().time() - began < 2 and not _lines(caplog, "writes_without_client_at_stop")


@pytest.mark.parametrize("shutdown", [0.5, 1.0])
async def test_a_request_in_progress_holds_the_stop_for_twice_the_shutdown_wait_and_no_longer(
    moto_aws: None, make_world, caplog, shutdown: float
) -> None:
    """A Fargate task has 30 s between SIGTERM and SIGKILL. The HTTP library waits for requests of clients
    that are still connected: first for the handler to finish, then - after marking the request's body as
    cancelled, which does not stop a handler waiting for the authorizer - the same time again, and only then
    it cancels the handler. So a request in progress holds the stop for TWICE the setting, and then the entry
    reaches its cleanup and the wait for writes without their client. (The library's own default, 60 s twice,
    is far beyond the kill.)"""
    import asyncio

    drain = 0.4
    world = await make_world(
        iam=True,
        guarded=True,
        env={"ENTRY_SHUTDOWN_TIMEOUT_SECONDS": str(shutdown), "ENTRY_API_DETACHED_DRAIN_SECONDS": str(drain)},
    )
    world.authorizer.delay_seconds = 8
    _, writer = await asyncio.open_connection("127.0.0.1", world.port)
    writer.write(request_bytes("POST", APPROVE, "Authorization: Bearer alice"))  # the client stays connected
    await writer.drain()
    await asyncio.sleep(0.2)
    began = asyncio.get_running_loop().time()
    await world.stop()
    took = asyncio.get_running_loop().time() - began
    expected = 2 * shutdown + drain
    # Twice the wait plus the drain - not once (that would be 0.5 s or 1 s less), and not the authorizer's 8 s.
    assert expected - 0.15 <= took <= expected + 0.45, (took, expected)
    # Cancelled by the stop, handed over, given the bounded wait, and said to have been cancelled.
    (finished,) = _lines(caplog, "write_finished_without_client")
    assert (finished["forwarded"], finished["ended"]) == (False, "cancelled")
    assert _lines(caplog, "writes_without_client_at_stop") == [{"finished": 0, "cancelled": 1, "waited_seconds": drain}]
    writer.close()


def test_the_process_and_the_tests_stop_the_same_way() -> None:
    """The stop timeout is passed where the process builds its runner (the tests build their own)."""
    import inspect

    import coa_entry.__main__ as main
    from coa_entry.config import ConfigError, load_config

    assert "shutdown_timeout=config.shutdown_timeout_seconds" in inspect.getsource(main.serve)
    base = {"ENTRY_PUBLIC_ORIGIN": "https://203.0.113.10:8443", "AWS_REGION": "cn-northwest-1"}
    base["ENTRY_ALLOW_PLAINTEXT"] = "true"
    config = load_config(base)
    assert (config.shutdown_timeout_seconds, config.api_detached_drain_seconds) == (10.0, 5.0)
    # The library applies the shutdown wait twice; then the wait for writes without their client. Together
    # inside the 30 s a Fargate task has before it is killed, with room for the rest of the cleanup.
    assert 2 * config.shutdown_timeout_seconds + config.api_detached_drain_seconds <= 25
    # Zero means "no limit" to the library: refused, as is anything that is not a positive number.
    for value in ("0", "0.0", "-1", "nan"):
        with pytest.raises(ConfigError, match="ENTRY_SHUTDOWN_TIMEOUT_SECONDS"):
            load_config({**base, "ENTRY_SHUTDOWN_TIMEOUT_SECONDS": value})
    assert load_config({**base, "ENTRY_API_DETACHED_DRAIN_SECONDS": "0"}).api_detached_drain_seconds == 0


async def test_cancelled_writes_have_ended_and_said_so_before_the_stop_goes_on(
    moto_aws: None, make_world, caplog
) -> None:
    """The entry waits for the writes it cancels: their lines are written and what they held is back before
    the count is logged and the outgoing session is closed."""
    world = await make_world(iam=True, guarded=True, env={"ENTRY_API_DETACHED_DRAIN_SECONDS": "0.2"})
    world.authorizer.delay_seconds = 5
    for _ in range(3):
        await _send_and_leave(world, request_bytes("POST", APPROVE, "Authorization: Bearer alice"))
    from coa_entry.app import AUTHORIZED_API_KEY

    api = world.app[AUTHORIZED_API_KEY]
    await _until(lambda: len(api._detached) == 3)  # noqa: SLF001 - all three have been handed over
    await api.finish_detached(0.2)
    # At the moment finish_detached returns - no further turn of the event loop - all three have ended.
    events = [record.getMessage() for record in caplog.records if record.name == "coa_entry.api_auth"]
    assert events[-4:] == ["write_finished_without_client"] * 3 + ["writes_without_client_at_stop"]
    assert not api._detached and not api._detached_by_address  # noqa: SLF001
