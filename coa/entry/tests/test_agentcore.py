import asyncio
import json
import time

import jwt
import pytest
from coa_entry import FORWARDED_TOKEN_HEADER

from .conftest import SSM_PREFIX, World, WorldFactory
from .fakes import ACCOUNT, MCP_ARN, SERVE_ARN, SigningKey, make_mcp_token, make_token, token_for
from .test_api_auth import ONE_CALLER_MAY_FILL_IT

SESSION = "playground-session-0123456789abcdef0123456789"


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def test_valid_token_is_forwarded_in_a_sigv4_signed_request(world: World, signing_key: SigningKey) -> None:
    token = make_token(signing_key)
    response = await world.client.post(
        "/agentcore/serve/",
        json={"query": "revenue by region", "stream": True},
        headers={**bearer(token), "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": SESSION},
    )
    assert response.status == 200
    assert response.headers["Content-Type"] == "text/event-stream"
    event = json.loads((await response.text()).removeprefix("data: "))
    # The fake only answers 200 after recomputing the SigV4 signature, with the token header among the signed ones.
    assert event["forwardedToken"] == token
    assert event["authorizationScheme"] == "AWS4-HMAC-SHA256"
    assert event["session"] == SESSION
    assert json.loads(event["payload"]) == {"query": "revenue by region", "stream": True}

    (sent,) = world.agentcore.requests
    assert sent.method == "POST"
    assert (
        sent.raw_path
        == "/runtimes/" + SERVE_ARN.replace(":", "%3A").replace("/", "%2F") + "/invocations?qualifier=DEFAULT"
    )
    assert "Bearer" not in sent.header("authorization")
    assert sent.header("cookie") is None


async def test_session_and_request_ids_come_back(world: World, signing_key: SigningKey) -> None:
    response = await world.client.post(
        "/agentcore/serve/",
        json={},
        headers={**bearer(make_token(signing_key)), "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": SESSION},
    )
    assert response.headers["X-Amzn-Bedrock-AgentCore-Runtime-Session-Id"] == SESSION
    assert response.headers["x-amzn-RequestId"].startswith("aws-req-")
    assert len(response.headers["X-Coa-Entry-Request-Id"]) == 32
    assert response.headers["Cache-Control"] == "no-store"


async def test_mcp_prefix_invokes_the_mcp_runtime_and_passes_mcp_headers(world: World, signing_key: SigningKey) -> None:
    response = await world.client.post(
        "/agentcore/mcp/",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "mode": "json"},
        headers={
            **bearer(make_mcp_token(signing_key)),
            "Accept": "application/json, text/event-stream",
            "Mcp-Session-Id": "mcp-session-1",
            "Mcp-Protocol-Version": "2025-06-18",
        },
    )
    assert response.status == 200
    assert response.headers["Content-Type"].startswith("application/json")
    assert response.headers["Mcp-Session-Id"] == "mcp-session-1"
    assert (await response.json())["result"] == {"ok": True}
    (sent,) = world.agentcore.requests
    assert MCP_ARN.replace(":", "%3A").replace("/", "%2F") in sent.raw_path
    assert sent.header("mcp-session-id") == "mcp-session-1"
    assert sent.header("mcp-protocol-version") == "2025-06-18"
    assert sent.header("accept") == "application/json, text/event-stream"


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Basic dXNlcjpwYXNz"},
        {"Authorization": "Bearer not-a-jwt"},
    ],
)
async def test_missing_or_malformed_token_is_refused_without_an_aws_call(world: World, headers: dict) -> None:
    response = await world.client.post("/agentcore/serve/", json={}, headers=headers)
    assert response.status == 401
    assert response.headers["WWW-Authenticate"].startswith("Bearer")
    assert world.agentcore.requests == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"exp": int(time.time()) - 300},
        {"iss": "https://evil.example/idp/realms/platform"},
        {"aud": "another-client"},
        {"_alg": "none", "_key": None},
        {"_kid": "invented"},
    ],
    ids=["expired", "wrong-issuer", "wrong-audience", "unsigned", "unknown-key"],
)
async def test_invalid_tokens_are_refused_without_an_aws_call(
    world: World, signing_key: SigningKey, overrides: dict
) -> None:
    response = await world.client.post(
        "/agentcore/serve/", json={}, headers=bearer(make_token(signing_key, **overrides))
    )
    assert response.status == 401
    body = await response.text()
    assert body == '{"message": "A valid token is required."}'  # no reason, no echo of the token
    assert world.agentcore.requests == []


@pytest.mark.parametrize(
    "overrides",
    [{"email": None}, {"email": ""}, {"email": "  "}, {"email": ["a@example.com"]}, {"email_verified": False}],
    ids=["no-email", "empty", "blank", "not-text", "says-unverified"],
)
async def test_a_token_without_a_verified_address_is_refused_on_both_paths(
    world: World, signing_key: SigningKey, overrides: dict
) -> None:
    """An application for an account has no address: its token, should one ever be issued, opens nothing here."""
    for path in ("/agentcore/mcp/", "/agentcore/serve/"):
        response = await world.client.post(path, json={}, headers=bearer(token_for(path, signing_key, **overrides)))
        assert response.status == 401, path
        assert await response.text() == '{"message": "A valid token is required."}'
    assert world.agentcore.requests == []


async def test_an_issuer_that_does_not_say_whether_the_address_is_verified_is_taken_at_its_word(
    world: World, signing_key: SigningKey
) -> None:
    for path, verified in (("/agentcore/mcp/", None), ("/agentcore/mcp/", True)):
        token = token_for(path, signing_key, email_verified=verified)
        assert (await world.client.post(path, json={}, headers=bearer(token))).status != 401


async def test_forged_token_is_refused(world: World, other_key: SigningKey) -> None:
    for path in ("/agentcore/mcp/", "/agentcore/serve/"):
        forged = token_for(path, other_key, email="admin@example.com", groups=["Admin"])
        response = await world.client.post(path, json={}, headers=bearer(forged))
        assert response.status == 401
    assert world.agentcore.requests == []


async def test_client_supplied_forwarding_header_alone_is_not_an_identity(
    world: World, signing_key: SigningKey
) -> None:
    response = await world.client.post(
        "/agentcore/serve/", json={}, headers={FORWARDED_TOKEN_HEADER: make_token(signing_key)}
    )
    assert response.status == 401
    assert world.agentcore.requests == []


async def test_client_supplied_forwarding_header_is_replaced_by_the_verified_token(
    world: World, signing_key: SigningKey, other_key: SigningKey
) -> None:
    mine = make_token(signing_key)
    victim = make_token(other_key, sub="victim", email="victim@example.com")
    response = await world.client.post(
        "/agentcore/serve/",
        json={},
        headers={**bearer(mine), FORWARDED_TOKEN_HEADER: victim, FORWARDED_TOKEN_HEADER.lower() + "x": "ignored"},
    )
    assert response.status == 200
    (sent,) = world.agentcore.requests
    assert sent.headers[FORWARDED_TOKEN_HEADER.lower()] == [mine]
    assert victim not in json.dumps(sent.headers)


async def test_other_client_headers_do_not_reach_agentcore(world: World, signing_key: SigningKey) -> None:
    response = await world.client.post(
        "/agentcore/serve/",
        json={},
        headers={
            **bearer(make_token(signing_key)),
            "X-Amzn-Bedrock-AgentCore-Runtime-User-Id": "someone-else",
            "X-Amz-Security-Token": "client-token",
            "X-Amzn-Trace-Id": "Root=1-client",
            "Cookie": "session=abc",
            "X-Forwarded-For": "10.0.0.1",
        },
    )
    assert response.status == 200
    (sent,) = world.agentcore.requests
    assert sent.header("x-amzn-bedrock-agentcore-runtime-user-id") is None
    assert sent.header("x-amz-security-token") != "client-token"
    assert sent.header("x-amzn-trace-id") is None
    assert sent.header("cookie") is None
    assert sent.header("x-forwarded-for") is None


async def test_stream_is_relayed_event_by_event(world: World, signing_key: SigningKey) -> None:
    response = await world.client.post(
        "/agentcore/serve/", json={"mode": "gated"}, headers=bearer(make_token(signing_key))
    )
    assert response.status == 200
    # The fake holds the rest of the stream until this first event has travelled through the entry.
    first = await asyncio.wait_for(response.content.readuntil(b"\n\n"), timeout=5)
    assert b"forwardedToken" in first
    assert not world.agentcore.gate.is_set()
    world.agentcore.gate.set()
    rest = await asyncio.wait_for(response.content.read(), timeout=5)
    assert rest == b'data: {"type": "token", "text": "second"}\n\ndata: {"type": "done"}\n\n'


async def test_client_disconnect_closes_the_upstream_call(world: World, signing_key: SigningKey) -> None:
    response = await world.client.post(
        "/agentcore/serve/", json={"mode": "hang"}, headers=bearer(make_token(signing_key))
    )
    await asyncio.wait_for(response.content.readuntil(b"\n\n"), timeout=5)
    response.close()  # the browser tab is closed mid-answer
    await asyncio.wait_for(world.agentcore.client_gone.wait(), timeout=5)


async def test_upstream_cut_mid_stream_is_not_presented_as_a_complete_answer(
    world: World, signing_key: SigningKey
) -> None:
    import aiohttp

    response = await world.client.post(
        "/agentcore/serve/", json={"mode": "cut"}, headers=bearer(make_token(signing_key))
    )
    assert response.status == 200
    with pytest.raises(aiohttp.ClientPayloadError):
        await response.read()


@pytest.mark.parametrize("method", ["GET", "DELETE", "PUT", "OPTIONS"])
async def test_only_post_is_offered(world: World, signing_key: SigningKey, method: str) -> None:
    response = await world.client.request(method, "/agentcore/mcp/", headers=bearer(make_mcp_token(signing_key)))
    assert response.status == 405
    assert response.headers["Allow"] == "POST"
    assert world.agentcore.requests == []


async def test_body_limit(make_world: WorldFactory, signing_key: SigningKey) -> None:
    world = await make_world(env={"ENTRY_MAX_AGENTCORE_BODY_BYTES": "1024"})
    headers = bearer(make_token(signing_key))
    assert (await world.client.post("/agentcore/serve/", data=b"x" * 1024, headers=headers)).status == 200
    assert (await world.client.post("/agentcore/serve/", data=b"x" * 1025, headers=headers)).status == 413

    async def chunks():
        for _ in range(4):
            yield b"x" * 512

    assert (await world.client.post("/agentcore/serve/", data=chunks(), headers=headers)).status == 413
    assert len(world.agentcore.requests) == 1


@pytest.mark.parametrize("value", ["a\tb", "x" * 257, "s p a c e"])
async def test_session_header_is_bounded(world: World, signing_key: SigningKey, value: str) -> None:
    response = await world.client.post(
        "/agentcore/serve/",
        json={},
        headers={**bearer(make_token(signing_key)), "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": value},
    )
    assert response.status == 400
    assert world.agentcore.requests == []


async def test_backend_parameter_absent_gives_503_to_an_authenticated_caller_and_names_it_in_the_log_only(
    make_world: WorldFactory, signing_key: SigningKey, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    caplog.set_level(logging.INFO)
    world = await make_world(register_backends=False)
    for path, leaf in (("/agentcore/serve/", "serve-runtime-arn"), ("/agentcore/mcp/", "mcp-runtime-arn")):
        response = await world.client.post(path, json={}, headers=bearer(token_for(path, signing_key)))
        assert response.status == 503
        text = await response.text()
        assert "not been registered" in text
        assert SSM_PREFIX not in text and leaf not in text  # nothing about the deployment's naming
        logged = [getattr(record, "fields", {}) for record in caplog.records if record.name == "coa_entry.access"]
        assert any(fields.get("backend_missing") == f"{SSM_PREFIX}/{leaf}" for fields in logged)
    assert world.agentcore.requests == []


async def test_an_unauthenticated_caller_learns_nothing_about_the_backends(make_world: WorldFactory) -> None:
    world = await make_world(register_backends=False)
    for headers in ({}, {"Authorization": "Bearer forged.token.value"}):
        response = await world.client.post("/agentcore/serve/", json={}, headers=headers)
        assert response.status == 401  # not the 503 an authenticated caller gets
        assert "registered" not in await response.text()


async def test_backend_registered_later_is_picked_up(make_world: WorldFactory, signing_key: SigningKey) -> None:
    world = await make_world(register_backends=False)
    headers = bearer(make_token(signing_key))
    assert (await world.client.post("/agentcore/serve/", json={}, headers=headers)).status == 503
    world.parameters[f"{SSM_PREFIX}/serve-runtime-arn"] = SERVE_ARN
    await world.registry.refresh()
    assert (await world.client.post("/agentcore/serve/", json={}, headers=headers)).status == 200
    mcp_headers = bearer(make_mcp_token(signing_key))
    assert (await world.client.post("/agentcore/mcp/", json={}, headers=mcp_headers)).status == 503


async def test_token_verification_not_configured_fails_closed(
    make_world: WorldFactory, signing_key: SigningKey
) -> None:
    world = await make_world(
        env={
            "ENTRY_OIDC_ISSUER": "",
            "ENTRY_OIDC_MCP_AUDIENCES": "",
            "ENTRY_OIDC_CONSOLE_AUDIENCE": "",
            "ENTRY_OIDC_CONSOLE_AUTHORIZED_PARTIES": "",
            "ENTRY_OIDC_CONSOLE_ADDRESSES": "",
            "ENTRY_OIDC_JWKS_URI": "",
        }
    )
    for path in ("/agentcore/serve/", "/agentcore/mcp/"):
        response = await world.client.post(path, json={}, headers=bearer(token_for(path, signing_key)))
        assert response.status == 503
    assert world.agentcore.requests == []


@pytest.mark.parametrize(
    ("unset", "closed", "open_"),
    [
        (
            {"ENTRY_OIDC_MCP_AUDIENCES": ""},
            "/agentcore/mcp/",
            "/agentcore/serve/",
        ),
        (
            {
                "ENTRY_OIDC_CONSOLE_AUDIENCE": "",
                "ENTRY_OIDC_CONSOLE_AUTHORIZED_PARTIES": "",
                "ENTRY_OIDC_CONSOLE_ADDRESSES": "",
            },
            "/agentcore/serve/",
            "/agentcore/mcp/",
        ),
    ],
)
async def test_each_route_is_closed_without_its_own_rule_and_does_not_borrow_the_others(
    make_world: WorldFactory, signing_key: SigningKey, unset: dict, closed: str, open_: str
) -> None:
    world = await make_world(env=unset)
    for token in (make_token(signing_key), make_mcp_token(signing_key)):
        assert (await world.client.post(closed, json={}, headers=bearer(token))).status == 503
    assert world.agentcore.requests == []
    assert (await world.client.post(open_, json={}, headers=bearer(token_for(open_, signing_key)))).status == 200


async def test_identity_provider_unreachable_is_503_not_401(make_world: WorldFactory, signing_key: SigningKey) -> None:
    world = await make_world()
    world.idp.jwks_status = 500
    response = await world.client.post("/agentcore/serve/", json={}, headers=bearer(make_token(signing_key)))
    assert response.status == 503
    assert world.agentcore.requests == []


async def test_aws_service_errors_do_not_leak_account_details(world: World, signing_key: SigningKey) -> None:
    headers = bearer(make_token(signing_key))
    denied = await world.client.post("/agentcore/serve/", json={"mode": "aws-error"}, headers=headers)
    # The entry's role was refused: that is a gateway fault, not the user's token expiring.
    assert denied.status == 502
    text = await denied.text()
    assert ACCOUNT not in text and "assumed-role" not in text
    assert json.loads(text)["errorType"] == "AccessDeniedException"

    bare = await world.client.post("/agentcore/serve/", json={"mode": "bare-forbidden"}, headers=headers)
    assert bare.status == 502  # never a 401/403: the caller's token was fine
    assert ACCOUNT not in await bare.text()

    throttled = await world.client.post("/agentcore/serve/", json={"mode": "throttle"}, headers=headers)
    assert throttled.status == 429
    assert ACCOUNT not in await throttled.text()


async def test_no_failed_call_body_is_passed_on(world: World, signing_key: SigningKey) -> None:
    """Every non-2xx answer gets the entry's body: status, AWS error name if any, ids — never upstream text."""
    headers = {**bearer(make_token(signing_key)), "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": SESSION}
    for mode, status in (("runtime-error", 400), ("leaky-404", 404), ("leaky-500", 500)):
        response = await world.client.post("/agentcore/serve/", json={"mode": mode}, headers=headers)
        assert response.status == status, mode
        body = await response.json()
        assert body == {"message": "The runtime call failed."}, mode
        assert ACCOUNT not in await response.text()
        assert response.headers["x-amzn-RequestId"].startswith("aws-req-")
        assert response.headers["X-Amzn-Bedrock-AgentCore-Runtime-Session-Id"] == SESSION


async def test_a_redirect_from_agentcore_is_not_followed_or_passed_on(world: World, signing_key: SigningKey) -> None:
    response = await world.client.post(
        "/agentcore/serve/", json={"mode": "redirect"}, headers=bearer(make_token(signing_key)), allow_redirects=False
    )
    assert response.status == 502 and "Location" not in response.headers
    assert len(world.agentcore.requests) == 1


async def test_runtime_unreachable_is_502(make_world: WorldFactory, signing_key: SigningKey) -> None:
    world = await make_world(env={"ENTRY_AGENTCORE_ENDPOINT": "http://127.0.0.1:9"})
    response = await world.client.post("/agentcore/serve/", json={}, headers=bearer(make_token(signing_key)))
    assert response.status == 502


def _sse_events(text: str) -> list[tuple[str | None, str]]:
    """``(event name, data)`` of each event of an SSE body, as a client's parser delivers them."""
    events = []
    for block in text.split("\n\n"):
        name, data = None, []
        for line in block.split("\n"):
            if line.startswith("event:"):
                name = line[6:].strip()
            elif line.startswith("data:"):
                data.append(line[5:].lstrip(" "))
        if data:
            events.append((name, "\n".join(data)))
    return events


async def test_a_silent_serve_stream_is_ended_with_an_error_event_the_web_app_can_read(
    make_world: WorldFactory, signing_key: SigningKey
) -> None:
    """AgentCore drops an invocation that stays silent long enough and tells the caller nothing. The
    entry ends the stream itself, earlier, and says so in the stream's own format instead of cutting it."""
    world = await make_world(env={"ENTRY_AGENTCORE_IDLE_TIMEOUT_SECONDS": "1"})
    response = await world.client.post(
        "/agentcore/serve/",
        json={"mode": "silent", "requestId": "req-7", "query": "revenue"},
        headers=bearer(make_token(signing_key)),
    )
    assert response.status == 200
    text = (await asyncio.wait_for(response.read(), timeout=10)).decode()  # ends properly: no payload error
    events = _sse_events(text)
    parsed = []
    for _, data in events:
        try:
            parsed.append(json.loads(data))
        except ValueError:
            parsed.append(None)  # the event the runtime had begun and never finished: skipped by the web app
    assert "forwardedToken" in parsed[0]  # the runtime's first event went through
    assert parsed[1] is None
    error = parsed[-1]
    assert error == {
        "type": "error",
        "requestId": "req-7",
        "timestamp": error["timestamp"],
        "payload": {
            "error": "TimeoutError",
            "message": "The answer stopped arriving and was ended after 1 seconds of silence. Please ask again.",
            "statusCode": 504,
        },
    }
    assert text.endswith("\n\n") and len(events) == 3


async def test_a_silent_mcp_stream_is_ended_with_a_json_rpc_error_for_the_request(
    make_world: WorldFactory, signing_key: SigningKey
) -> None:
    world = await make_world(env={"ENTRY_AGENTCORE_IDLE_TIMEOUT_SECONDS": "1"})
    call = {"jsonrpc": "2.0", "id": 41, "method": "tools/call", "params": {"name": "query"}, "mode": "silent"}
    response = await world.client.post("/agentcore/mcp/", json=call, headers=bearer(make_mcp_token(signing_key)))
    assert response.status == 200
    text = (await asyncio.wait_for(response.read(), timeout=10)).decode()
    name, data = _sse_events(text)[-1]
    assert name == "message"
    assert json.loads(data) == {
        "jsonrpc": "2.0",
        "id": 41,
        "error": {
            "code": -32000,
            "message": "The answer stopped arriving and was ended after 1 seconds of silence. Please ask again.",
        },
    }


async def test_a_silent_stream_with_no_request_to_answer_is_cut_not_ended_as_if_complete(
    make_world: WorldFactory, signing_key: SigningKey
) -> None:
    import aiohttp

    world = await make_world(env={"ENTRY_AGENTCORE_IDLE_TIMEOUT_SECONDS": "1"})
    notification = {"jsonrpc": "2.0", "method": "notifications/progress", "mode": "silent"}  # no id
    response = await world.client.post(
        "/agentcore/mcp/", json=notification, headers=bearer(make_mcp_token(signing_key))
    )
    assert response.status == 200
    with pytest.raises(aiohttp.ClientPayloadError):
        await asyncio.wait_for(response.read(), timeout=10)


def test_what_is_written_into_a_silent_stream_depends_on_its_format_and_the_request() -> None:
    from coa_entry.agentcore import silence_farewell

    def farewell(body: object, *, mcp: bool, content_type: str = "text/event-stream") -> bytes | None:
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        return silence_farewell(mcp=mcp, request_body=raw, content_type=content_type, seconds=780)

    serve = farewell({"query": "x"}, mcp=False)
    assert serve is not None and serve.startswith(b"\n\ndata: ") and serve.endswith(b"\n\n")
    event = json.loads(serve.split(b"data: ", 1)[1])
    assert (event["type"], event["requestId"], event["payload"]["statusCode"]) == ("error", "", 504)
    assert "780 seconds" in event["payload"]["message"]
    assert farewell({"requestId": 5}, mcp=False) is not None  # a non-string request id is not echoed
    assert json.loads(farewell({"requestId": 5}, mcp=False).split(b"data: ", 1)[1])["requestId"] == ""  # type: ignore[union-attr]
    assert farewell(b"not json", mcp=False) is not None and farewell(b"", mcp=False) is not None
    # The stream's content type decides whether anything can be appended at all.
    assert farewell({"query": "x"}, mcp=False, content_type="Text/Event-Stream; charset=utf-8") is not None
    for content_type in ("application/json", "", "text/plain", "application/x-ndjson"):
        assert farewell({"query": "x"}, mcp=False, content_type=content_type) is None
        assert farewell({"jsonrpc": "2.0", "id": 1, "method": "x"}, mcp=True, content_type=content_type) is None
    # MCP: only a single request with an id has something to answer.
    assert farewell({"jsonrpc": "2.0", "id": "abc", "method": "x"}, mcp=True) is not None
    for body in (
        {"jsonrpc": "2.0", "method": "notifications/x"},
        [{"jsonrpc": "2.0", "id": 1, "method": "x"}],
        {"jsonrpc": "2.0", "id": None, "method": "x"},
        {"jsonrpc": "2.0", "id": True, "method": "x"},
        {"jsonrpc": "2.0", "id": 1.5, "method": "x"},
        b"not json",
    ):
        assert farewell(body, mcp=True) is None


async def test_a_runtime_that_never_starts_answering_is_a_504(
    make_world: WorldFactory, signing_key: SigningKey
) -> None:
    world = await make_world(env={"ENTRY_AGENTCORE_IDLE_TIMEOUT_SECONDS": "1"})
    response = await world.client.post(
        "/agentcore/serve/", json={"mode": "never"}, headers=bearer(make_token(signing_key))
    )
    assert response.status == 504
    assert (await response.json())["message"] == "The runtime did not answer in time."


def test_the_idle_timeout_defaults_below_the_point_where_agentcore_has_lost_the_stream() -> None:
    from coa_entry.config import ConfigError, load_config

    base = {
        "ENTRY_PUBLIC_ORIGIN": "https://203.0.113.10:8443",
        "AWS_REGION": "cn-northwest-1",
        "ENTRY_ALLOW_PLAINTEXT": "true",
    }
    assert load_config(base).agentcore_idle_timeout_seconds == 780
    assert load_config({**base, "ENTRY_AGENTCORE_IDLE_TIMEOUT_SECONDS": "899"}).agentcore_idle_timeout_seconds == 899
    for value in ("900", "900.0", "901", "3600"):
        with pytest.raises(ConfigError, match="ENTRY_AGENTCORE_IDLE_TIMEOUT_SECONDS must be below 900"):
            load_config({**base, "ENTRY_AGENTCORE_IDLE_TIMEOUT_SECONDS": value})


@pytest.mark.parametrize("route", ["/agentcore/serve/", "/agentcore/mcp/"])
async def test_a_user_in_no_group_has_no_groups_claim_and_is_served_like_anybody_else(
    world: World, signing_key: SigningKey, route: str
) -> None:
    """A self-hosted Keycloak leaves the ``groups`` claim out altogether for a user in no group. The entry reads
    no group from the token: it verifies it and hands the same token on, to both runtimes."""
    token = token_for(route, signing_key, groups=None)
    assert "groups" not in jwt.decode(token, options={"verify_signature": False})
    response = await world.client.post(route, json={"query": "x"}, headers=bearer(token))
    assert response.status == 200
    event = json.loads((await response.text()).removeprefix("data: "))
    assert event["forwardedToken"] == token
    (sent,) = world.agentcore.requests
    forwarded = {name.lower(): value for name, value in sent.headers.items()}
    assert not any("group" in name for name in forwarded)  # nothing derived from groups travels beside the token


# ── Verified users share one budget for request bodies held in memory ────────────────────────────────────────


def _question(mode: str, size: int) -> bytes:
    """A JSON body of exactly ``size`` bytes that asks the fake runtime for ``mode``."""
    body = json.dumps({"mode": mode, "pad": ""}).encode()
    return json.dumps({"mode": mode, "pad": "p" * (size - len(body))}).encode()


async def test_bodies_of_questions_in_flight_cannot_exceed_the_budget(
    make_world: WorldFactory, signing_key: SigningKey, caplog: pytest.LogCaptureFixture
) -> None:
    """A question's body is held until its answer has ended and a verified user's connection is never closed to
    make room: the budget is what keeps any number of large questions from taking the task's memory."""
    world = await make_world(
        env={
            "ENTRY_MAX_AGENTCORE_BODY_BYTES": "1000",
            "ENTRY_AGENTCORE_BODY_BUDGET_BYTES": "2500",
            **ONE_CALLER_MAY_FILL_IT("AGENTCORE", 2500),
        }
    )
    headers = {**bearer(make_token(signing_key)), "Content-Type": "application/json"}

    async def ask(path: str, mode: str, size: int):
        asked_as = {**bearer(token_for(path, signing_key)), "Content-Type": "application/json"}
        return await world.client.post(path, data=_question(mode, size), headers=asked_as)

    # Two answers that go on: one from each runtime - the budget is one for both.
    first = await ask("/agentcore/serve/", "hang", 1000)
    second = await ask("/agentcore/mcp/", "hang", 1000)
    for response in (first, second):
        await asyncio.wait_for(response.content.readuntil(b"\n\n"), timeout=5)

    refused = await ask("/agentcore/serve/", "plain", 1000)
    assert refused.status == 503
    assert refused.headers["Retry-After"] == "2"
    assert await refused.json() == {"message": "The service is busy. Try again shortly.", "code": "EntryBusy"}
    (event,) = [record for record in caplog.records if record.getMessage() == "body_budget_exhausted"]
    assert event.levelname == "WARNING"
    assert event.fields == {
        "budget": "agentcore",
        "limit_bytes": 2500,
        "held_bytes": 2000,
        "asked_bytes": 1000,
        "callers": 1,
        "refused_since_start": 1,
    }
    assert len(world.agentcore.requests) == 2  # the refused question never reached AgentCore

    # A question that fits what is left is answered.
    assert (await ask("/agentcore/serve/", "plain", 400)).status == 200
    # When the answers end - here the clients go away - their share comes back: three at once fit again.
    first.close()
    second.close()
    await asyncio.sleep(0.3)
    third = [await ask("/agentcore/serve/", "hang", 800) for _ in range(3)]
    assert [response.status for response in third] == [200, 200, 200]
    assert (await ask("/agentcore/serve/", "plain", 200)).status == 503
    for response in third:
        response.close()
    await asyncio.sleep(0.3)
    # Refused and failed requests give their share back too.
    for _ in range(4):
        assert (await ask("/agentcore/serve/", "aws-error", 1000)).status != 200
        assert (await world.client.post("/agentcore/serve/", data=b"x" * 1001, headers=headers)).status == 413
    assert [(await ask("/agentcore/serve/", "plain", 1000)).status for _ in range(3)] == [200, 200, 200]


async def test_a_question_that_does_not_fit_is_refused_before_its_body_is_read(
    make_world: WorldFactory, signing_key: SigningKey
) -> None:
    world = await make_world(
        env={
            "ENTRY_MAX_AGENTCORE_BODY_BYTES": "1000",
            "ENTRY_AGENTCORE_BODY_BUDGET_BYTES": "1500",
            **ONE_CALLER_MAY_FILL_IT("AGENTCORE", 1500),
        }
    )
    token = make_token(signing_key)
    held = await world.client.post("/agentcore/serve/", data=_question("hang", 1000), headers=bearer(token))
    await asyncio.wait_for(held.content.readuntil(b"\n\n"), timeout=5)

    reader, writer = await asyncio.open_connection("127.0.0.1", world.port)
    head = f"POST /agentcore/serve/ HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {token}\r\n"
    # Only the head is sent: the answer cannot have waited for a body.
    writer.write((head + "Content-Length: 600\r\n\r\n").encode())
    answer = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
    assert answer.startswith(b"HTTP/1.1 503 ") and b"Retry-After: 2\r\n" in answer
    writer.close()

    # Without a valid token the answer is 401 as ever: the budget says nothing to a caller who is not verified.
    refused = await world.client.post("/agentcore/serve/", data=_question("plain", 600), headers=bearer("nonsense"))
    assert refused.status == 401
    held.close()


async def test_a_chunked_question_sets_aside_the_whole_limit_only_while_it_arrives(
    make_world: WorldFactory, signing_key: SigningKey
) -> None:
    world = await make_world(
        env={
            "ENTRY_MAX_AGENTCORE_BODY_BYTES": "1000",
            "ENTRY_AGENTCORE_BODY_BUDGET_BYTES": "1500",
            **ONE_CALLER_MAY_FILL_IT("AGENTCORE", 1500),
        }
    )
    token = make_token(signing_key)
    headers = bearer(token)
    body = _question("hang", 100)
    reader, writer = await asyncio.open_connection("127.0.0.1", world.port)
    writer.write(
        f"POST /agentcore/serve/ HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {token}\r\n"
        f"Transfer-Encoding: chunked\r\n\r\n{len(body):x}\r\n".encode()
        + body
        + b"\r\n"
    )
    await writer.drain()
    await asyncio.sleep(0.3)  # verified, and still uploading: its length is unknown, so 1000 bytes are set aside
    assert (await world.client.post("/agentcore/serve/", data=_question("plain", 600), headers=headers)).status == 503
    writer.write(b"0\r\n\r\n")
    assert (await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)).startswith(b"HTTP/1.1 200 ")
    # The body is complete and 100 bytes long: while its answer goes on, only those stay set aside.
    assert (await world.client.post("/agentcore/serve/", data=_question("plain", 1000), headers=headers)).status == 200
    assert (await world.client.post("/agentcore/serve/", data=_question("plain", 400), headers=headers)).status == 200
    writer.close()
    await asyncio.sleep(0.3)
    # And when it is over exactly its share has come back, no more: the budget is what it was.
    held = await world.client.post("/agentcore/serve/", data=_question("hang", 1000), headers=headers)
    await asyncio.wait_for(held.content.readuntil(b"\n\n"), timeout=5)
    assert (await world.client.post("/agentcore/serve/", data=_question("plain", 600), headers=headers)).status == 503
    assert (await world.client.post("/agentcore/serve/", data=_question("plain", 500), headers=headers)).status == 200
    held.close()


def test_the_agentcore_budget_cannot_be_smaller_than_one_request_body() -> None:
    from coa_entry.config import ConfigError, load_config

    base = {
        "ENTRY_PUBLIC_ORIGIN": "https://203.0.113.10:8443",
        "AWS_REGION": "cn-northwest-1",
        "ENTRY_ALLOW_PLAINTEXT": "true",
    }
    config = load_config(base)
    assert (config.agentcore_body_budget_bytes, config.max_agentcore_body_bytes) == (64 * 1024 * 1024, 1024 * 1024)
    with pytest.raises(ConfigError, match="ENTRY_AGENTCORE_BODY_BUDGET_BYTES"):
        load_config({**base, "ENTRY_AGENTCORE_BODY_BUDGET_BYTES": str(1024 * 1024 - 1)})


# ── ...and no one caller can take the budget from the others ─────────────────────────────────────────────────


async def test_one_user_cannot_make_everybody_elses_questions_wait(
    make_world: WorldFactory, signing_key: SigningKey, caplog: pytest.LogCaptureFixture
) -> None:
    """Default sizes. One signed-in user opens 70 questions of the per-request limit (1 MiB), which together
    would use up the 64 MiB budget, and their answers go on. He gets four; everybody else is served."""
    # Every question comes from the console's host; here three loopback addresses stand for three such hosts.
    world = await make_world(env={"ENTRY_OIDC_CONSOLE_ADDRESSES": "127.0.3.1 127.0.3.2 127.0.3.9"})
    mallory = bearer(make_token(signing_key, sub="sub-mallory"))
    bystander = bearer(make_token(signing_key, sub="sub-bystander"))
    big = _question("hang", 1024 * 1024)

    async def ask_from(source: str, headers: dict[str, str], body: bytes) -> tuple[int, bytes]:
        reader, writer = await asyncio.open_connection("127.0.0.1", world.port, local_addr=(source, 0))
        head = f"POST /agentcore/serve/ HTTP/1.1\r\nHost: x\r\nAuthorization: {headers['Authorization']}\r\n"
        writer.write(head.encode() + f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
        await writer.drain()
        status = int((await asyncio.wait_for(reader.readline(), timeout=5)).split()[1])
        rest = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
        held.append(writer)
        return status, rest

    held: list[asyncio.StreamWriter] = []
    try:
        statuses = [(await ask_from("127.0.3.1", mallory, big))[0] for _ in range(70)]
        assert statuses == [200] * 4 + [429] * 66
        assert world.agentcore_body_budget.held_bytes == 4 * 1024 * 1024
        events = [record for record in caplog.records if record.getMessage() == "body_share_exhausted"]
        assert len(events) == 66 and (events[0].fields["budget"], events[0].fields["scope"]) == ("agentcore", "user")
        assert len(world.agentcore.requests) == 4  # the refused ones never reached AgentCore

        # A bystander asks throughout - from elsewhere and from behind mallory's address.
        for _ in range(10):
            for source in ("127.0.3.2", "127.0.3.1"):
                status, _ = await ask_from(source, bystander, _question("plain", 300))
                assert status == 200
        # Mallory is told it is him, from whatever address; his share is used up to the byte.
        status, rest = await ask_from("127.0.3.9", mallory, _question("plain", 300))
        assert status == 429 and b"Retry-After: 2\r\n" in rest
        assert not [record for record in caplog.records if record.getMessage() == "body_budget_exhausted"]
    finally:
        for writer in held:
            writer.close()
    await asyncio.sleep(0.3)
    assert world.agentcore_body_budget.held_bytes == 0
    assert (await ask_from("127.0.3.9", mallory, _question("plain", 300)))[0] == 200
    held[-1].close()


async def test_an_address_has_its_own_share_of_the_agentcore_budget(
    make_world: WorldFactory, signing_key: SigningKey
) -> None:
    world = await make_world(
        env={
            "ENTRY_MAX_AGENTCORE_BODY_BYTES": "1000",
            "ENTRY_AGENTCORE_BODY_USER_SHARE_BYTES": "2000",
            "ENTRY_AGENTCORE_BODY_ADDRESS_SHARE_BYTES": "4000",
            "ENTRY_AGENTCORE_BODY_BUDGET_BYTES": "100000",
        }
    )
    users = [bearer(make_token(signing_key, sub=f"sub-{index}")) for index in range(3)]
    streams = [
        await world.client.post("/agentcore/serve/", data=_question("hang", 1000), headers=users[index // 2])
        for index in range(4)
    ]
    assert [response.status for response in streams] == [200] * 4  # two users, 2000 each: the address's 4000
    refused = await world.client.post("/agentcore/serve/", data=_question("plain", 100), headers=users[2])
    assert refused.status == 429
    assert (await refused.json())["code"] == "EntryCallerBusy"
    for response in streams:
        response.close()


@pytest.mark.parametrize("value", ["nan", "NaN", "inf", "-inf", "infinity"])
@pytest.mark.parametrize(
    "name", ["ENTRY_AGENTCORE_IDLE_TIMEOUT_SECONDS", "ENTRY_MAX_CONNECTIONS", "ENTRY_API_BODY_BUDGET_BYTES"]
)
def test_a_numeric_setting_that_is_not_a_finite_number_stops_the_entry(name: str, value: str) -> None:
    """``nan`` is neither below 1 nor at or above 900: the two bounds of the idle timeout alone do not stop it."""
    from coa_entry.config import ConfigError, load_config

    base = {"ENTRY_PUBLIC_ORIGIN": "https://203.0.113.10:8443", "AWS_REGION": "cn-northwest-1"}
    with pytest.raises(ConfigError, match=name):
        load_config({**base, "ENTRY_ALLOW_PLAINTEXT": "true", name: value})


# ── AgentCore's retryable conflict is retried by the entry, and nothing else is ─────────────────────────────


@pytest.fixture
def quick_retries(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The real schedule shortened a hundredfold (2, 4, 8, 16 ms; cap 50 ms); returns the waits as they happen."""
    import coa_entry.agentcore as module

    monkeypatch.setattr(module, "_CONFLICT_RETRY_BASE_SECONDS", 0.002)
    monkeypatch.setattr(module, "_CONFLICT_RETRY_CAP_SECONDS", 0.5)
    waits: list[float] = []
    real_sleep = asyncio.sleep

    async def recording_sleep(delay: float, *args: object) -> None:
        if 0.001 < delay < 0.05:  # the retry waits; the fakes' and the listener's own sleeps are not these
            waits.append(delay)
        await real_sleep(delay, *args)

    monkeypatch.setattr(module.asyncio, "sleep", recording_sleep)
    return waits


def _retried(caplog: pytest.LogCaptureFixture) -> list[dict]:
    return [record.fields for record in caplog.records if record.getMessage() == "agentcore_call_retried"]


def _conflict(times: int, then: str = "echo", **extra: object) -> dict:
    return {"mode": "conflict", "times": times, "then": then, "nonce": time.time_ns(), **extra}


@pytest.mark.parametrize(
    ("path", "runtime", "arn"), [("/agentcore/serve/", "serve", SERVE_ARN), ("/agentcore/mcp/", "mcp", MCP_ARN)]
)
async def test_a_retryable_conflict_is_sent_again_and_the_client_gets_the_answer(
    world: World,
    signing_key: SigningKey,
    quick_retries: list[float],
    caplog: pytest.LogCaptureFixture,
    path: str,
    runtime: str,
    arn: str,
) -> None:
    """The first question after some idle minutes can meet "Session operation in progress, please retry" (409,
    RetryableConflictException) while the session is being provisioned. Every AWS SDK repeats that call; the
    entry makes the call by hand and does the same."""
    caplog.set_level("INFO", logger="coa_entry")
    token = token_for(path, signing_key)
    question = _conflict(2, query="revenue by region")
    response = await world.client.post(
        path, json=question, headers={**bearer(token), "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": SESSION}
    )
    assert response.status == 200
    event = json.loads((await response.text()).removeprefix("data: "))
    assert json.loads(event["payload"]) == question and event["forwardedToken"] == token

    calls = world.agentcore.requests
    assert len(calls) == 3  # refused twice, answered the third time
    # The same invocation each time: runtime, body, the user's token header and the session id...
    assert {call.raw_path for call in calls} == {
        "/runtimes/" + arn.replace(":", "%3A").replace("/", "%2F") + "/invocations?qualifier=DEFAULT"
    }
    assert {call.body for call in calls} == {json.dumps(question).encode()}
    assert {call.header(FORWARDED_TOKEN_HEADER.lower()) for call in calls} == {token}
    assert {call.header("x-amzn-bedrock-agentcore-runtime-session-id") for call in calls} == {SESSION}
    # ...each one signed (the fake answers 403 to a signature it cannot recompute).
    assert all(call.header("authorization").startswith("AWS4-HMAC-SHA256 ") for call in calls)

    assert len(quick_retries) == 2
    assert 0.0016 <= quick_retries[0] <= 0.0024 and 0.0032 <= quick_retries[1] <= 0.0048  # 2 and 4 ms, +-20 %
    lines = _retried(caplog)
    assert [(line["runtime"], line["attempt"], line["status"], line["error_type"]) for line in lines] == [
        (runtime, 1, 409, "RetryableConflictException"),
        (runtime, 2, 409, "RetryableConflictException"),
    ]
    assert [line["wait_ms"] for line in lines] == [round(wait * 1000) for wait in quick_retries]
    assert all(
        len(line["request_id"]) == 32
        and set(line) == {"request_id", "runtime", "attempt", "wait_ms", "status", "error_type"}
        for line in lines
    )
    (access,) = [r.fields for r in caplog.records if r.getMessage() == "request"]
    assert (access["status"], access["agentcore_retries"], access["upstream_status"]) == (200, 2, 200)
    # Nothing of the content, the token or the session in what was logged for the retries; no failure logged.
    logged = "".join(json.dumps(line) for line in lines)
    assert "revenue" not in logged and token not in logged and SESSION not in logged
    assert not [r for r in caplog.records if r.getMessage() == "agentcore_call_failed"]
    assert world.agentcore_body_budget.held_bytes == 0


async def test_a_conflict_that_does_not_end_is_passed_on_unchanged_after_five_attempts(
    world: World, signing_key: SigningKey, quick_retries: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="coa_entry")
    response = await world.client.post(
        "/agentcore/serve/",
        json=_conflict(99),
        headers={**bearer(make_token(signing_key)), "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": SESSION},
    )
    # Exactly what the client got before there was a retry.
    assert response.status == 409
    assert await response.json() == {"message": "The runtime call failed.", "errorType": "RetryableConflictException"}
    assert response.headers["x-amzn-RequestId"].startswith("aws-req-")
    assert response.headers["X-Amzn-Bedrock-AgentCore-Runtime-Session-Id"] == SESSION
    assert "Retry-After" not in response.headers
    assert len(world.agentcore.requests) == 5 and len(quick_retries) == 4  # the first attempt and four more
    for wait, nominal in zip(quick_retries, (0.002, 0.004, 0.008, 0.016), strict=True):
        assert nominal * 0.8 <= wait <= nominal * 1.2
    assert [line["attempt"] for line in _retried(caplog)] == [1, 2, 3, 4]
    # The failure is logged once, for the answer that was passed on - with AgentCore's own text.
    (failed,) = [r.fields for r in caplog.records if r.getMessage() == "agentcore_call_failed"]
    assert (failed["status"], failed["error_type"]) == (409, "RetryableConflictException")
    assert "Session operation in progress" in failed["detail"]
    (access,) = [r.fields for r in caplog.records if r.getMessage() == "request"]
    assert (access["status"], access["agentcore_retries"]) == (409, 4)
    assert world.agentcore_body_budget.held_bytes == 0


@pytest.mark.parametrize(
    ("mode", "status"),
    [
        ("plain-conflict", 409),  # the other 409: a conflict that is not modelled as retryable
        ("throttle", 429),
        ("aws-error", 502),  # AgentCore refused the entry's own call (403): reported as a bad gateway
        ("runtime-error", 400),
        ("leaky-500", 500),
        ("leaky-404", 404),
        ("redirect", 502),
    ],
)
async def test_no_other_answer_is_sent_again(
    world: World,
    signing_key: SigningKey,
    quick_retries: list[float],
    caplog: pytest.LogCaptureFixture,
    mode: str,
    status: int,
) -> None:
    caplog.set_level("INFO", logger="coa_entry")
    response = await world.client.post(
        "/agentcore/serve/", json={"mode": mode}, headers=bearer(make_token(signing_key))
    )
    assert response.status == status
    assert len(world.agentcore.requests) == 1 and quick_retries == [] and _retried(caplog) == []


async def test_a_runtime_that_cannot_be_reached_or_does_not_answer_is_not_tried_again(
    make_world: WorldFactory, signing_key: SigningKey, quick_retries: list[float]
) -> None:
    unreachable = await make_world(env={"ENTRY_AGENTCORE_ENDPOINT": "http://127.0.0.1:9"})
    response = await unreachable.client.post("/agentcore/serve/", json={}, headers=bearer(make_token(signing_key)))
    assert response.status == 502 and quick_retries == []
    silent = await make_world(env={"ENTRY_AGENTCORE_IDLE_TIMEOUT_SECONDS": "1"})
    response = await silent.client.post(
        "/agentcore/serve/", json={"mode": "never"}, headers=bearer(make_token(signing_key))
    )
    assert response.status == 504 and len(silent.agentcore.requests) == 1 and quick_retries == []


@pytest.mark.parametrize("then", ["cut", "silent"])
async def test_an_answer_that_has_begun_is_never_repeated(
    make_world: WorldFactory, signing_key: SigningKey, quick_retries: list[float], then: str
) -> None:
    """After a retried conflict the runtime starts to answer and the stream then breaks, or falls silent: the
    client has received part of an answer, so there is no further attempt whatever happens to it."""
    import aiohttp

    world = await make_world(env={"ENTRY_AGENTCORE_IDLE_TIMEOUT_SECONDS": "1"})
    response = await world.client.post(
        "/agentcore/serve/", json=_conflict(1, then=then, requestId="req-1"), headers=bearer(make_token(signing_key))
    )
    assert response.status == 200
    if then == "cut":
        with pytest.raises(aiohttp.ClientPayloadError):
            await response.read()
    else:
        assert "TimeoutError" in (await asyncio.wait_for(response.read(), timeout=10)).decode()
    assert len(world.agentcore.requests) == 2 and len(quick_retries) == 1  # the conflict, then the one answer


async def test_a_client_that_leaves_during_the_wait_ends_the_attempts(
    make_world: WorldFactory, signing_key: SigningKey, monkeypatch: pytest.MonkeyPatch
) -> None:
    import coa_entry.agentcore as module

    monkeypatch.setattr(module, "_CONFLICT_RETRY_BASE_SECONDS", 1.0)  # the first wait: about a second
    world = await make_world(guarded=True)
    token = make_token(signing_key)
    body = json.dumps(_conflict(99)).encode()
    _, writer = await asyncio.open_connection("127.0.0.1", world.port)
    writer.write(
        f"POST /agentcore/serve/ HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {token}\r\n"
        f"Content-Length: {len(body)}\r\n\r\n".encode()
        + body
    )
    await writer.drain()
    await asyncio.sleep(0.4)  # refused once; the entry is waiting to try again
    assert len(world.agentcore.requests) == 1
    writer.transport.abort()
    await asyncio.sleep(1.6)  # well past the wait
    assert len(world.agentcore.requests) == 1  # no second attempt for a client that has gone
    assert world.agentcore_body_budget.held_bytes == 0


async def test_with_retries_set_to_zero_the_conflict_is_passed_on_at_once(
    make_world: WorldFactory, signing_key: SigningKey, quick_retries: list[float]
) -> None:
    world = await make_world(env={"ENTRY_AGENTCORE_CONFLICT_RETRIES": "0"})
    response = await world.client.post("/agentcore/serve/", json=_conflict(1), headers=bearer(make_token(signing_key)))
    assert response.status == 409 and len(world.agentcore.requests) == 1 and quick_retries == []


async def test_the_conflict_is_only_ever_retried_for_a_caller_whose_token_has_been_verified(
    world: World, signing_key: SigningKey, other_key: SigningKey, quick_retries: list[float]
) -> None:
    """The retry lengthens how long a request is held only after the entry has verified the token and set the
    body's share aside: a caller without a valid token is answered 401 at once and AgentCore is never called."""
    began = time.monotonic()
    for headers in ({}, bearer("not-a-token"), bearer(make_token(other_key))):
        response = await world.client.post("/agentcore/serve/", json=_conflict(99), headers=headers)
        assert response.status == 401
    assert world.agentcore.requests == [] and quick_retries == [] and time.monotonic() - began < 1


def test_the_schedule_of_waits_and_its_cap() -> None:
    """With the real numbers: 0.2, 0.4, 0.8, 1.6 s, each within 20 %; four retries; nothing past 5 s."""
    from types import SimpleNamespace

    from coa_entry.agentcore import AgentCoreProxy
    from coa_entry.config import load_config

    base = {"ENTRY_PUBLIC_ORIGIN": "https://203.0.113.10:8443", "AWS_REGION": "cn-northwest-1"}
    config = load_config({**base, "ENTRY_ALLOW_PLAINTEXT": "true"})
    assert config.agentcore_conflict_retries == 4
    proxy = AgentCoreProxy.__new__(AgentCoreProxy)
    proxy._config = config  # noqa: SLF001

    def answer(status: int = 409, error_type: str | None = "RetryableConflictException:http://internal/") -> object:
        return SimpleNamespace(status=status, headers={"x-amzn-ErrorType": error_type} if error_type else {})

    for _ in range(200):  # the jitter is random: many draws stay inside the band
        waits = [proxy._conflict_wait(answer(), retries, 0.0) for retries in range(4)]  # noqa: SLF001
        for wait, nominal in zip(waits, (0.2, 0.4, 0.8, 1.6), strict=True):
            assert wait is not None and nominal * 0.8 <= wait <= nominal * 1.2
    assert len({proxy._conflict_wait(answer(), 0, 0.0) for _ in range(20)}) > 1  # noqa: SLF001  it does vary
    assert proxy._conflict_wait(answer(), 4, 0.0) is None  # noqa: SLF001  four retries, not five
    # The cap counts from the first attempt: a wait that would end after 5 s is not begun.
    assert proxy._conflict_wait(answer(), 3, 3.0) is not None  # noqa: SLF001  3.0 + at most 1.92
    assert proxy._conflict_wait(answer(), 3, 3.8) is None  # noqa: SLF001  3.8 + at least 1.28
    assert proxy._conflict_wait(answer(), 0, 4.9) is None  # noqa: SLF001
    # Only this status with this error type.
    for other in (
        answer(409, "ConflictException"),
        answer(409, None),
        answer(409, "RetryableConflictExceptionX"),
        answer(429, "ThrottlingException"),
        answer(500, "RetryableConflictException"),
        answer(200, "RetryableConflictException"),
        answer(503, "InternalServerException"),
    ):
        assert proxy._conflict_wait(other, 0, 0.0) is None  # noqa: SLF001
    assert proxy._conflict_wait(answer(409, "RetryableConflictException"), 0, 0.0) is not None  # noqa: SLF001
    from coa_entry.config import ConfigError

    for bad in ("-1", "nan", "many"):
        with pytest.raises(ConfigError, match="ENTRY_AGENTCORE_CONFLICT_RETRIES"):
            load_config({**base, "ENTRY_ALLOW_PLAINTEXT": "true", "ENTRY_AGENTCORE_CONFLICT_RETRIES": bad})
