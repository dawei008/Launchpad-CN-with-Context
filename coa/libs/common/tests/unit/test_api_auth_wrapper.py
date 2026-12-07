# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Tests for coa_common.api_auth_wrapper (docs/cn/interfaces/api-auth.md)."""

from __future__ import annotations

import base64
import copy
import json
import logging
import sys
import types
import zlib
from typing import Any

import pytest
from coa_common import api_auth_wrapper as wrapper

pytestmark = pytest.mark.unit

ACCOUNT = "123456789012"
ENTRY_ROLE_ARN = f"arn:aws-cn:iam::{ACCOUNT}:role/coa-dev-entry-task"
ENTRY_USER_ARN = f"arn:aws-cn:sts::{ACCOUNT}:assumed-role/coa-dev-entry-task/0a1b2c3d4e5f"
ENTRY_ROLE_ID = "AROAEXAMPLEENTRYROLE1"
SESSION_TOKEN = "IQoJb3JpZ2luX2VjE-session-token-must-never-be-logged"
USER_TOKEN = "eyJhbGciOiJSUzI1NiJ9.user-token-must-never-be-logged.sig"
TARGET_MODULE = "fake_target_module"

ENVELOPE: dict[str, Any] = {
    "principalId": "alice@example.com",
    "context": {
        "userId": "alice@example.com",
        "sub": "9f1c2d3e",
        "email": "alice@example.com",
        "groups": "analysts,stewards",
        "globalRoles": "",
        "tokenType": "jwt",
    },
    "route": {
        "httpMethod": "GET",
        "resource": "/namespaces/{namespaceId}/metrics",
        "pathParameters": {"namespaceId": "0b6f5c0e-1111-4222-8333-444455556666"},
    },
}

# The entry re-implements the encoder; this is the vector it must reproduce for ENVELOPE
# (compact separators, keys in the order above).
ENVELOPE_V1 = "v1." + base64.urlsafe_b64encode(
    json.dumps(ENVELOPE, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
).decode("ascii").rstrip("=")


class Calls:
    """Records what the stock handler was called with."""

    def __init__(self) -> None:
        self.events: list[Any] = []
        self.contexts: list[Any] = []
        self.result: Any = {"statusCode": 200, "headers": {"X-Stock": "1"}, "body": '{"ok":true}'}

    def handler(self, event: Any, context: Any) -> Any:
        self.events.append(event)
        self.contexts.append(context)
        return self.result


class LambdaContext:
    aws_request_id = "req-1234"


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> Calls:
    """A fake stock handler importable as ``fake_target_module.handler``."""
    recorder = Calls()
    module = types.ModuleType(TARGET_MODULE)
    module.handler = recorder.handler  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, TARGET_MODULE, module)
    wrapper._reset_for_tests()
    yield recorder
    wrapper._reset_for_tests()


@pytest.fixture
def entry_iam(monkeypatch: pytest.MonkeyPatch, calls: Calls) -> Calls:
    for name in (
        "COA_API_AUTH_MODE",
        "COA_API_AUTH_TARGET_HANDLER",
        "COA_API_AUTH_ENTRY_ROLE_ARN",
        "COA_API_AUTH_ENTRY_ROLE_ID",
        "COA_API_AUTH_DIRECT_INVOKE",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("COA_API_AUTH_MODE", "entry-iam")
    monkeypatch.setenv("COA_API_AUTH_TARGET_HANDLER", f"{TARGET_MODULE}.handler")
    monkeypatch.setenv("COA_API_AUTH_ENTRY_ROLE_ARN", ENTRY_ROLE_ARN)
    return calls


def api_event(
    *,
    user_arn: str | None = ENTRY_USER_ARN,
    caller: str | None = f"{ENTRY_ROLE_ID}:0a1b2c3d4e5f",
    context_header: str | None = ENVELOPE_V1,
    user_authorization: str | None = f"Bearer {USER_TOKEN}",
    method: str = "GET",
    resource: str = "/namespaces/{namespaceId}/metrics",
    path_parameters: dict[str, str] | None = None,
) -> dict[str, Any]:
    """An event as API Gateway builds it for an AWS_IAM method."""
    if path_parameters is None:
        path_parameters = {"namespaceId": "0b6f5c0e-1111-4222-8333-444455556666"}
    headers = {
        "Accept": "application/json",
        "Host": "abc123.execute-api.cn-northwest-1.amazonaws.com.cn",
        "x-amz-date": "20261127T160000Z",
        "x-amz-security-token": SESSION_TOKEN,
        "x-amzn-vpce-id": "vpce-0123456789abcdef0",
        "x-amzn-vpc-id": "vpc-0123456789abcdef0",
        "X-Forwarded-For": "203.0.113.9, 10.0.1.23",
    }
    if context_header is not None:
        headers["X-Coa-Authorizer-Context"] = context_header
    if user_authorization is not None:
        headers["X-Coa-User-Authorization"] = user_authorization
    return {
        "resource": resource,
        "path": resource.replace("{namespaceId}", "0b6f5c0e-1111-4222-8333-444455556666"),
        "httpMethod": method,
        "headers": headers,
        "multiValueHeaders": {name: [value] for name, value in headers.items()},
        "queryStringParameters": None,
        "multiValueQueryStringParameters": None,
        "pathParameters": path_parameters or None,
        "stageVariables": None,
        "requestContext": {
            "accountId": ACCOUNT,
            "apiId": "abc123",
            "stage": "prod",
            "requestId": "apigw-req-1",
            "httpMethod": method,
            "resourcePath": resource,
            "identity": {
                "userArn": user_arn,
                "caller": caller,
                "user": caller,
                "accountId": ACCOUNT,
                "accessKey": "ASIAEXAMPLEEXAMPLE000",
                "sourceIp": "10.0.1.23",
                "vpcId": "vpc-0123456789abcdef0",
                "vpceId": "vpce-0123456789abcdef0",
                "principalOrgId": None,
                "userAgent": None,
            },
        },
        "body": None,
        "isBase64Encoded": False,
    }


def assert_refused(response: Any, calls: Calls, status: int = 403) -> None:
    assert calls.events == [], "the stock handler must not run"
    assert response["statusCode"] == status
    expected = {"message": "Forbidden"} if status == 403 else {"message": "Internal server error"}
    assert json.loads(response["body"]) == expected
    assert response["headers"]["Content-Type"] == "application/json"
    assert response["headers"]["Cache-Control"] == "no-store"


# ── Encoding ────────────────────────────────────────────────────────────────


def test_encode_small_envelope_is_plain_v1():
    assert wrapper.encode_authorizer_context(ENVELOPE) == ENVELOPE_V1
    assert wrapper.decode_authorizer_context(ENVELOPE_V1) == ENVELOPE


def test_encode_switches_to_compressed_form_when_plain_is_too_long():
    envelope = copy.deepcopy(ENVELOPE)
    envelope["context"]["groups"] = ",".join(f"team-{i:04d}" for i in range(900))
    value = wrapper.encode_authorizer_context(envelope)
    assert value.startswith("v1z.")
    assert len(value.encode("ascii")) <= wrapper.MAX_HEADER_VALUE_BYTES
    assert wrapper.decode_authorizer_context(value) == envelope


def test_encode_refuses_what_does_not_fit_even_compressed():
    import secrets

    envelope = copy.deepcopy(ENVELOPE)
    envelope["context"]["groups"] = secrets.token_hex(16000)  # incompressible
    with pytest.raises(wrapper.AuthorizerContextTooLargeError):
        wrapper.encode_authorizer_context(envelope)


def test_encode_validates_the_envelope():
    envelope = copy.deepcopy(ENVELOPE)
    envelope["context"]["groups"] = ["a", "b"]
    with pytest.raises(ValueError):
        wrapper.encode_authorizer_context(envelope)


def test_integration_latency_round_trips():
    envelope = {**copy.deepcopy(ENVELOPE), "integrationLatency": 12}
    assert wrapper.decode_authorizer_context(wrapper.encode_authorizer_context(envelope)) == envelope


def _v1(obj: Any) -> str:
    raw = obj if isinstance(obj, bytes) else json.dumps(obj).encode("utf-8")
    return "v1." + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _mutated(**changes: Any) -> dict[str, Any]:
    envelope = copy.deepcopy(ENVELOPE)
    envelope.update(changes)
    return envelope


MALFORMED_VALUES = {
    "empty": "",
    "no scheme": ENVELOPE_V1[3:],
    "unknown scheme": "v2." + ENVELOPE_V1[3:],
    "scheme case": "V1." + ENVELOPE_V1[3:],
    "not base64url": "v1.@@@not-base64@@@",
    "standard base64 alphabet": "v1." + base64.b64encode(b'{"a":"\xff\xfe\xfd"}').decode("ascii"),
    "padding": ENVELOPE_V1 + "=",
    "character outside the alphabet": ENVELOPE_V1[:20] + "!" + ENVELOPE_V1[20:],
    "white space inside": ENVELOPE_V1[:20] + " " + ENVELOPE_V1[20:],
    "trailing newline": ENVELOPE_V1 + "\n",
    "one character too many": ENVELOPE_V1 + "A",
    "not json": _v1(b"\x00\x01 not json"),
    "not utf-8": _v1(b'{"principalId":"\xff"}'),
    "json array": _v1([1, 2]),
    "json string": _v1("alice"),
    "missing principalId": _v1({k: v for k, v in ENVELOPE.items() if k != "principalId"}),
    "missing context": _v1({k: v for k, v in ENVELOPE.items() if k != "context"}),
    "missing route": _v1({k: v for k, v in ENVELOPE.items() if k != "route"}),
    "extra member": _v1(_mutated(isAdmin=True)),
    "empty principalId": _v1(_mutated(principalId="")),
    "principalId not a string": _v1(_mutated(principalId=7)),
    "context not an object": _v1(_mutated(context="x")),
    "context value not a string": _v1(_mutated(context={"groups": ["a"]})),
    "context value bool": _v1(_mutated(context={"canViewSource": True})),
    "principalId inside context": _v1(_mutated(context={"principalId": "mallory"})),
    "route not an object": _v1(_mutated(route="GET /x")),
    "route missing resource": _v1(_mutated(route={"httpMethod": "GET", "pathParameters": {}})),
    "route extra member": _v1(
        _mutated(route={"httpMethod": "GET", "resource": "/x", "pathParameters": {}, "path": "/x"})
    ),
    "route method lower case": _v1(_mutated(route={"httpMethod": "get", "resource": "/x", "pathParameters": {}})),
    "pathParameters null": _v1(_mutated(route={"httpMethod": "GET", "resource": "/x", "pathParameters": None})),
    "pathParameters value not a string": _v1(
        _mutated(route={"httpMethod": "GET", "resource": "/x", "pathParameters": {"a": 1}})
    ),
    "latency negative": _v1(_mutated(integrationLatency=-1)),
    "latency bool": _v1(_mutated(integrationLatency=True)),
    "latency float": _v1(_mutated(integrationLatency=1.5)),
    "compressed garbage": "v1z." + base64.urlsafe_b64encode(b"not zlib").decode("ascii").rstrip("="),
    "compressed with trailing bytes": "v1z."
    + base64.urlsafe_b64encode(zlib.compress(json.dumps(ENVELOPE).encode()) + b"extra").decode("ascii").rstrip("="),
}


@pytest.mark.parametrize("value", MALFORMED_VALUES.values(), ids=MALFORMED_VALUES.keys())
def test_decode_refuses_malformed_values(value):
    with pytest.raises(wrapper.AuthorizerContextError):
        wrapper.decode_authorizer_context(value)


def test_decode_refuses_a_value_over_the_header_limit():
    envelope = copy.deepcopy(ENVELOPE)
    envelope["context"]["groups"] = "g" * 7000
    value = _v1(envelope)
    assert len(value) > wrapper.MAX_HEADER_VALUE_BYTES
    with pytest.raises(wrapper.AuthorizerContextTooLargeError):
        wrapper.decode_authorizer_context(value)


def test_decode_stops_a_decompression_bomb():
    # 4 MB of zeros compress to a few KB: inside the header limit, far over the envelope limit.
    bomb = "v1z." + base64.urlsafe_b64encode(zlib.compress(b"0" * 4_000_000, 9)).decode("ascii").rstrip("=")
    assert len(bomb) <= wrapper.MAX_HEADER_VALUE_BYTES
    with pytest.raises(wrapper.AuthorizerContextTooLargeError):
        wrapper.decode_authorizer_context(bomb)


# ── Mode ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("mode", [None, "", "  ", "on", "true", "entry_iam", "Entry-IAM ", "iam"])
def test_unset_or_unknown_mode_refuses_everything(entry_iam, monkeypatch, mode):
    if mode is None:
        monkeypatch.delenv("COA_API_AUTH_MODE")
    else:
        monkeypatch.setenv("COA_API_AUTH_MODE", mode)
    assert_refused(wrapper.handler(api_event(), LambdaContext()), entry_iam, status=500)


def test_mode_off_calls_the_stock_handler_with_the_event_untouched(entry_iam, monkeypatch):
    monkeypatch.setenv("COA_API_AUTH_MODE", "off")
    monkeypatch.delenv("COA_API_AUTH_ENTRY_ROLE_ARN")
    event = api_event(user_arn=None, context_header=None, user_authorization=None)
    event["requestContext"]["authorizer"] = {"principalId": "stock@example.com"}
    before = copy.deepcopy(event)
    context = LambdaContext()

    result = wrapper.handler(event, context)

    assert result is entry_iam.result
    assert entry_iam.events[0] is event, "same object, not a copy"
    assert event == before
    assert entry_iam.contexts[0] is context


# ── The API Gateway path ────────────────────────────────────────────────────


def test_entry_role_gets_the_stock_event_shape(entry_iam):
    event = api_event()
    before = copy.deepcopy(event)
    context = LambdaContext()

    result = wrapper.handler(event, context)

    assert result is entry_iam.result, "the handler's response is passed through unchanged"
    assert entry_iam.contexts == [context]
    assert event == before, "the caller's event is not mutated"
    seen = entry_iam.events[0]
    assert seen["requestContext"]["authorizer"] == {**ENVELOPE["context"], "principalId": "alice@example.com"}
    assert seen["headers"]["Authorization"] == f"Bearer {USER_TOKEN}"
    assert seen["multiValueHeaders"]["Authorization"] == [f"Bearer {USER_TOKEN}"]
    for mapping in (seen["headers"], seen["multiValueHeaders"]):
        lowered = {name.lower() for name in mapping}
        assert "x-coa-authorizer-context" not in lowered
        assert "x-coa-user-authorization" not in lowered
        assert "x-amz-security-token" not in lowered
        assert "accept" in lowered and "x-forwarded-for" in lowered
    # Everything else is what API Gateway sent.
    for key in ("resource", "path", "httpMethod", "pathParameters", "queryStringParameters", "body"):
        assert seen[key] == before[key]
    assert seen["requestContext"]["identity"] == before["requestContext"]["identity"]


def test_stock_helpers_resolve_the_user_from_the_restored_event(entry_iam):
    from coa_common.response import get_caller_identity

    wrapper.handler(api_event(), LambdaContext())
    assert get_caller_identity(entry_iam.events[0]) == "alice@example.com"


def test_integration_latency_is_restored(entry_iam):
    value = wrapper.encode_authorizer_context({**copy.deepcopy(ENVELOPE), "integrationLatency": 37})
    wrapper.handler(api_event(context_header=value), LambdaContext())
    assert entry_iam.events[0]["requestContext"]["authorizer"]["integrationLatency"] == 37


def test_compressed_context_is_accepted(entry_iam):
    envelope = copy.deepcopy(ENVELOPE)
    envelope["context"]["groups"] = ",".join(f"team-{i:04d}" for i in range(900))
    wrapper.handler(api_event(context_header=wrapper.encode_authorizer_context(envelope)), LambdaContext())
    assert entry_iam.events[0]["requestContext"]["authorizer"]["groups"] == envelope["context"]["groups"]


def test_header_names_are_read_case_insensitively(entry_iam):
    event = api_event()
    for mapping, wrap in ((event["headers"], lambda v: v), (event["multiValueHeaders"], lambda v: v)):
        mapping["x-coa-authorizer-context"] = wrap(mapping.pop("X-Coa-Authorizer-Context"))
        mapping["X-COA-USER-AUTHORIZATION"] = wrap(mapping.pop("X-Coa-User-Authorization"))
    wrapper.handler(event, LambdaContext())
    assert entry_iam.events[0]["requestContext"]["authorizer"]["principalId"] == "alice@example.com"


def test_any_other_spelling_of_authorization_is_replaced(entry_iam):
    event = api_event()
    event["headers"]["authorization"] = "Bearer attacker-token"
    event["multiValueHeaders"]["authorization"] = ["Bearer attacker-token"]
    wrapper.handler(event, LambdaContext())
    seen = entry_iam.events[0]
    assert [n for n in seen["headers"] if n.lower() == "authorization"] == ["Authorization"]
    assert seen["headers"]["Authorization"] == f"Bearer {USER_TOKEN}"
    assert [n for n in seen["multiValueHeaders"] if n.lower() == "authorization"] == ["Authorization"]


def test_entry_role_with_an_iam_path_matches_by_name(entry_iam, monkeypatch):
    monkeypatch.setenv("COA_API_AUTH_ENTRY_ROLE_ARN", f"arn:aws-cn:iam::{ACCOUNT}:role/service/coa/coa-dev-entry-task")
    wrapper.handler(api_event(), LambdaContext())
    assert len(entry_iam.events) == 1


def test_a_route_without_path_parameters(entry_iam):
    envelope = copy.deepcopy(ENVELOPE)
    envelope["route"] = {"httpMethod": "GET", "resource": "/roles", "pathParameters": {}}
    event = api_event(context_header=wrapper.encode_authorizer_context(envelope), resource="/roles", path_parameters={})
    assert event["pathParameters"] is None  # what API Gateway sends
    wrapper.handler(event, LambdaContext())
    assert len(entry_iam.events) == 1


def test_handler_exceptions_propagate_as_in_stock(entry_iam, monkeypatch):
    def boom(event, context):
        raise RuntimeError("stock failure")

    monkeypatch.setattr(sys.modules[TARGET_MODULE], "handler", boom)
    wrapper._reset_for_tests()
    with pytest.raises(RuntimeError, match="stock failure"):
        wrapper.handler(api_event(), LambdaContext())


# ── Who is calling ──────────────────────────────────────────────────────────

OTHER_CALLERS = {
    "another role": f"arn:aws-cn:sts::{ACCOUNT}:assumed-role/coa-dev-other/session",
    "same name, another account": "arn:aws-cn:sts::210987654321:assumed-role/coa-dev-entry-task/session",
    "same name, another partition": f"arn:aws:sts::{ACCOUNT}:assumed-role/coa-dev-entry-task/session",
    "name is a prefix of the caller's": f"arn:aws-cn:sts::{ACCOUNT}:assumed-role/coa-dev-entry-task-evil/session",
    "caller's name is a prefix": f"arn:aws-cn:sts::{ACCOUNT}:assumed-role/coa-dev-entry/session",
    "name differs in case": f"arn:aws-cn:sts::{ACCOUNT}:assumed-role/COA-DEV-ENTRY-TASK/session",
    "role name in the session part": f"arn:aws-cn:sts::{ACCOUNT}:assumed-role/other/coa-dev-entry-task",
    "extra segment": f"arn:aws-cn:sts::{ACCOUNT}:assumed-role/x/coa-dev-entry-task/session",
    "no session": f"arn:aws-cn:sts::{ACCOUNT}:assumed-role/coa-dev-entry-task",
    "empty session": f"arn:aws-cn:sts::{ACCOUNT}:assumed-role/coa-dev-entry-task/",
    "the IAM role ARN itself": ENTRY_ROLE_ARN,
    "assumed-role under the iam service": f"arn:aws-cn:iam::{ACCOUNT}:assumed-role/coa-dev-entry-task/session",
    "role resource under sts": f"arn:aws-cn:sts::{ACCOUNT}:role/coa-dev-entry-task/session",
    "an IAM user": f"arn:aws-cn:iam::{ACCOUNT}:user/coa-dev-entry-task",
    "federated user": f"arn:aws-cn:sts::{ACCOUNT}:federated-user/coa-dev-entry-task",
    "root": f"arn:aws-cn:iam::{ACCOUNT}:root",
    "trailing newline": ENTRY_USER_ARN + "\n",
    "leading space": " " + ENTRY_USER_ARN,
    "not an arn": "coa-dev-entry-task",
}


@pytest.mark.parametrize("user_arn", OTHER_CALLERS.values(), ids=OTHER_CALLERS.keys())
def test_a_caller_other_than_the_entry_role_is_refused(entry_iam, user_arn):
    # The caller forges everything it can: a valid context header and the x-amzn-* headers.
    assert_refused(wrapper.handler(api_event(user_arn=user_arn), LambdaContext()), entry_iam)


@pytest.mark.parametrize("user_arn", [None, "", 7, ["arn"], {"arn": ENTRY_USER_ARN}])
def test_no_iam_identity_is_refused(entry_iam, user_arn):
    assert_refused(wrapper.handler(api_event(user_arn=user_arn), LambdaContext()), entry_iam)


@pytest.mark.parametrize("identity", [None, {}, "x", []])
def test_api_gateway_event_without_a_usable_identity_object_is_refused(entry_iam, identity):
    event = api_event()
    event["requestContext"]["identity"] = identity
    assert_refused(wrapper.handler(event, LambdaContext()), entry_iam)


def test_api_gateway_event_with_the_identity_key_removed_is_refused(entry_iam, monkeypatch):
    # apiId alone marks the event as coming through API Gateway, even with direct invocation allowed.
    monkeypatch.setenv("COA_API_AUTH_DIRECT_INVOKE", "allow")
    event = api_event()
    del event["requestContext"]["identity"]
    assert_refused(wrapper.handler(event, LambdaContext()), entry_iam)


def test_an_identity_alone_marks_the_event_as_coming_through_api_gateway(entry_iam, monkeypatch):
    monkeypatch.setenv("COA_API_AUTH_DIRECT_INVOKE", "allow")
    event = api_event(user_arn=f"arn:aws-cn:sts::{ACCOUNT}:assumed-role/coa-dev-other/session")
    del event["requestContext"]["apiId"]
    assert_refused(wrapper.handler(event, LambdaContext()), entry_iam)


def test_forged_amzn_headers_are_not_evidence(entry_iam):
    event = api_event(user_arn=f"arn:aws-cn:sts::{ACCOUNT}:assumed-role/coa-dev-other/session")
    forged = {
        "X-Amzn-Vpce-Id": "vpce-0123456789abcdef0",
        "x-amzn-requestcontext-identity-userarn": ENTRY_USER_ARN,
        "X-Amzn-Coa-Caller": ENTRY_ROLE_ARN,
        "X-Amz-Security-Token": SESSION_TOKEN,
    }
    event["headers"].update(forged)
    event["multiValueHeaders"].update({name: [value] for name, value in forged.items()})
    assert_refused(wrapper.handler(event, LambdaContext()), entry_iam)


def test_role_id_when_configured_must_match_too(entry_iam, monkeypatch):
    monkeypatch.setenv("COA_API_AUTH_ENTRY_ROLE_ID", ENTRY_ROLE_ID)
    wrapper.handler(api_event(), LambdaContext())
    assert len(entry_iam.events) == 1


@pytest.mark.parametrize(
    "caller",
    [
        "AROAANOTHERROLE000001:0a1b2c3d4e5f",  # a recreated role of the same name has a new id
        f"{ENTRY_ROLE_ID}X:session",
        f"x{ENTRY_ROLE_ID}:session",
        ENTRY_ROLE_ID,  # no session
        f"{ENTRY_ROLE_ID}:",  # empty session
        f"{ENTRY_ROLE_ID.lower()}:session",
        None,
        "",
        7,
    ],
)
def test_role_id_mismatch_is_refused(entry_iam, monkeypatch, caller):
    monkeypatch.setenv("COA_API_AUTH_ENTRY_ROLE_ID", ENTRY_ROLE_ID)
    assert_refused(wrapper.handler(api_event(caller=caller), LambdaContext()), entry_iam)


def test_an_authorizer_already_in_the_event_is_refused(entry_iam):
    event = api_event()
    event["requestContext"]["authorizer"] = {"principalId": "someone@example.com"}
    assert_refused(wrapper.handler(event, LambdaContext()), entry_iam)


def test_a_null_authorizer_key_is_refused_too(entry_iam):
    event = api_event()
    event["requestContext"]["authorizer"] = None
    assert_refused(wrapper.handler(event, LambdaContext()), entry_iam)


# ── The two headers ─────────────────────────────────────────────────────────


def test_missing_context_header_is_refused(entry_iam):
    assert_refused(wrapper.handler(api_event(context_header=None), LambdaContext()), entry_iam)


def test_missing_user_authorization_header_is_refused(entry_iam):
    assert_refused(wrapper.handler(api_event(user_authorization=None), LambdaContext()), entry_iam)


@pytest.mark.parametrize("value", ["", "   "])
def test_blank_user_authorization_is_refused(entry_iam, value):
    assert_refused(wrapper.handler(api_event(user_authorization=value), LambdaContext()), entry_iam)


@pytest.mark.parametrize("header", ["X-Coa-Authorizer-Context", "X-Coa-User-Authorization"])
def test_a_header_sent_twice_is_refused(entry_iam, header):
    event = api_event()
    event["multiValueHeaders"][header] = [event["headers"][header], event["headers"][header]]
    assert_refused(wrapper.handler(event, LambdaContext()), entry_iam)


@pytest.mark.parametrize("header", ["X-Coa-Authorizer-Context", "X-Coa-User-Authorization"])
def test_a_header_under_two_spellings_is_refused(entry_iam, header):
    event = api_event()
    event["headers"][header.lower()] = event["headers"][header]
    event["multiValueHeaders"][header.lower()] = [event["headers"][header]]
    assert_refused(wrapper.handler(event, LambdaContext()), entry_iam)


@pytest.mark.parametrize("header", ["X-Coa-Authorizer-Context", "X-Coa-User-Authorization"])
def test_two_spellings_in_the_single_value_map_alone_are_refused(entry_iam, header):
    event = api_event()
    event["headers"][header.upper()] = event["headers"][header]
    event["multiValueHeaders"] = None
    assert_refused(wrapper.handler(event, LambdaContext()), entry_iam)


@pytest.mark.parametrize("header", ["X-Coa-Authorizer-Context", "X-Coa-User-Authorization"])
def test_headers_and_multi_value_headers_must_agree(entry_iam, header):
    event = api_event()
    event["multiValueHeaders"][header] = ["v1.something-else"]
    assert_refused(wrapper.handler(event, LambdaContext()), entry_iam)


@pytest.mark.parametrize("header", ["X-Coa-Authorizer-Context", "X-Coa-User-Authorization"])
def test_a_non_string_header_value_is_refused(entry_iam, header):
    event = api_event()
    event["headers"][header] = ["list"]
    event["multiValueHeaders"][header] = [["list"]]
    assert_refused(wrapper.handler(event, LambdaContext()), entry_iam)


def test_headers_only_in_the_single_value_map_are_enough(entry_iam):
    event = api_event()
    event["multiValueHeaders"] = None
    wrapper.handler(event, LambdaContext())
    seen = entry_iam.events[0]
    assert seen["headers"]["Authorization"] == f"Bearer {USER_TOKEN}"
    assert seen["multiValueHeaders"] is None


@pytest.mark.parametrize("headers", [None, "x", []])
def test_an_event_without_a_header_map_is_refused(entry_iam, headers):
    event = api_event()
    event["headers"] = headers
    event["multiValueHeaders"] = None
    assert_refused(wrapper.handler(event, LambdaContext()), entry_iam)


def test_oversized_context_header_is_refused(entry_iam):
    envelope = copy.deepcopy(ENVELOPE)
    envelope["context"]["groups"] = "g" * 7000
    assert_refused(wrapper.handler(api_event(context_header=_v1(envelope)), LambdaContext()), entry_iam)


def test_oversized_user_authorization_is_refused(entry_iam):
    token = "Bearer " + "t" * wrapper.MAX_HEADER_VALUE_BYTES
    assert_refused(wrapper.handler(api_event(user_authorization=token), LambdaContext()), entry_iam)


def test_user_authorization_at_the_limit_is_accepted(entry_iam):
    token = "Bearer " + "t" * (wrapper.MAX_HEADER_VALUE_BYTES - len("Bearer "))
    wrapper.handler(api_event(user_authorization=token), LambdaContext())
    assert entry_iam.events[0]["headers"]["Authorization"] == token


@pytest.mark.parametrize("value", MALFORMED_VALUES.values(), ids=MALFORMED_VALUES.keys())
def test_malformed_context_header_is_refused(entry_iam, value):
    assert_refused(wrapper.handler(api_event(context_header=value), LambdaContext()), entry_iam)


# ── The route the decision was made for ─────────────────────────────────────


@pytest.mark.parametrize(
    ("method", "resource", "path_parameters"),
    [
        ("DELETE", "/namespaces/{namespaceId}/metrics", None),
        ("GET", "/namespaces/{namespaceId}/metrics/{name}", None),
        ("GET", "/namespaces/{namespaceId}/metrics", {"namespaceId": "ffffffff-1111-4222-8333-444455556666"}),
        ("GET", "/namespaces/{namespaceId}/metrics", {"namespaceId": "0B6F5C0E-1111-4222-8333-444455556666"}),
        (
            "GET",
            "/namespaces/{namespaceId}/metrics",
            {"namespaceId": "0b6f5c0e-1111-4222-8333-444455556666", "name": "revenue"},
        ),
        ("GET", "/namespaces/{namespaceId}/metrics", {}),
    ],
)
def test_route_mismatch_is_refused(entry_iam, method, resource, path_parameters):
    event = api_event(method=method, resource=resource, path_parameters=path_parameters)
    assert_refused(wrapper.handler(event, LambdaContext()), entry_iam)


def test_path_parameters_are_compared_as_delivered_not_decoded(entry_iam):
    envelope = copy.deepcopy(ENVELOPE)
    envelope["route"] = {
        "httpMethod": "GET",
        "resource": "/namespaces/{namespaceId}/ontologies/{ontologyId}",
        "pathParameters": {"namespaceId": "ns", "ontologyId": "http://example.org/o"},
    }
    event = api_event(
        context_header=wrapper.encode_authorizer_context(envelope),
        resource="/namespaces/{namespaceId}/ontologies/{ontologyId}",
        path_parameters={"namespaceId": "ns", "ontologyId": "http%3A%2F%2Fexample.org%2Fo"},
    )
    assert_refused(wrapper.handler(event, LambdaContext()), entry_iam)


def test_neither_header_value_is_logged_on_any_path(entry_iam, caplog, capfd):
    """The two headers the entry adds never reach a log record, stdout or stderr."""
    caplog.set_level(logging.DEBUG)
    context_value = ENVELOPE_V1
    token_value = f"Bearer {USER_TOKEN}"
    events = [
        api_event(),
        api_event(user_arn=None),
        api_event(user_arn=f"arn:aws-cn:sts::{ACCOUNT}:assumed-role/coa-dev-other/s"),
        api_event(method="DELETE"),
        api_event(user_authorization=None),
        api_event(context_header=None),
    ]
    duplicated = api_event()
    duplicated["multiValueHeaders"]["X-Coa-Authorizer-Context"] = [context_value, context_value]
    duplicated["multiValueHeaders"]["X-Coa-User-Authorization"] = [token_value, token_value]
    events.append(duplicated)
    for event in events:
        wrapper.handler(event, LambdaContext())
    out, err = capfd.readouterr()
    text = _logged(caplog) + out + err
    assert len(caplog.records) >= 6, "the refusals were logged"
    for fragment in (context_value, context_value[3:], context_value[3:43], token_value, USER_TOKEN, SESSION_TOKEN):
        assert fragment not in text
    assert "X-Coa-Authorizer-Context" not in text and "X-Coa-User-Authorization" not in text


# ── A request through API Gateway cannot pass for a direct invocation ───────
#
# The wrapper calls an event "through API Gateway" when ``requestContext`` is an object
# with the key ``identity`` or ``apiId``. API Gateway builds ``requestContext`` itself;
# what a caller of the API controls is the path, the query string, the headers and the
# body (and nothing of the stage variables). These tests put a look-alike of a direct
# event into each of those, from a caller that is not the entry, with direct invocation
# allowed: the request must still be judged as an API Gateway request and refused.

OTHER_ROLE = f"arn:aws-cn:sts::{ACCOUNT}:assumed-role/coa-dev-other/session"
DIRECT_LOOKALIKE = {"httpMethod": "GET", "resource": "/x", "requestContext": {"stage": "mcp"}}


def _hostile_body(event: dict[str, Any]) -> None:
    event["body"] = json.dumps(DIRECT_LOOKALIKE)


def _hostile_base64_body(event: dict[str, Any]) -> None:
    event["body"] = base64.b64encode(json.dumps(DIRECT_LOOKALIKE).encode()).decode()
    event["isBase64Encoded"] = True


def _hostile_headers(event: dict[str, Any]) -> None:
    forged = {
        "requestContext": "{}",
        "requestContext.identity": "",
        "identity": "null",
        "apiId": "",
        "X-Amzn-RequestContext": json.dumps({"stage": "mcp"}),
        "X-Amz-Invocation-Type": "RequestResponse",
        "X-Amz-Client-Context": base64.b64encode(b'{"custom":{"direct":true}}').decode(),
        "X-Coa-Api-Auth-Direct-Invoke": "allow",
        "COA_API_AUTH_DIRECT_INVOKE": "allow",
        "COA_API_AUTH_MODE": "off",
    }
    event["headers"].update(forged)
    event["multiValueHeaders"].update({name: [value] for name, value in forged.items()})


def _hostile_query(event: dict[str, Any]) -> None:
    query = {"requestContext": "", "requestContext[identity]": "", "identity": "", "apiId": "", "direct": "allow"}
    event["queryStringParameters"] = query
    event["multiValueQueryStringParameters"] = {name: [value, "x"] for name, value in query.items()}


def _hostile_path(event: dict[str, Any]) -> None:
    event["path"] = "/namespaces/requestContext/metrics/..%2F..%2FrequestContext"
    event["pathParameters"] = {"namespaceId": "requestContext", "identity": "", "apiId": ""}
    event["requestContext"]["path"] = "/prod" + event["path"]


def _hostile_stage_variables(event: dict[str, Any]) -> None:
    event["stageVariables"] = {"requestContext": "{}", "identity": "", "COA_API_AUTH_DIRECT_INVOKE": "allow"}


def _hostile_request_context_values(event: dict[str, Any]) -> None:
    # The parts of requestContext that echo something the caller sent.
    event["requestContext"]["identity"]["userAgent"] = json.dumps(DIRECT_LOOKALIKE)
    event["requestContext"]["domainName"] = "requestContext"
    event["requestContext"]["protocol"] = "HTTP/1.1\r\nrequestContext: {}"


def _hostile_top_level_duplicates(event: dict[str, Any]) -> None:
    # Keys beside requestContext that a sloppy classifier might consult.
    event["identity"] = None
    event["apiId"] = None
    event["scheduledRescan"] = True
    event["source"] = "aws.scheduler"


HOSTILE = {
    "body": _hostile_body,
    "base64 body": _hostile_base64_body,
    "headers": _hostile_headers,
    "query string": _hostile_query,
    "path and path parameters": _hostile_path,
    "stage variables": _hostile_stage_variables,
    "echoed values inside requestContext": _hostile_request_context_values,
    "look-alike keys at the top level": _hostile_top_level_duplicates,
}


@pytest.mark.parametrize("field", list(HOSTILE))
def test_api_gateway_request_cannot_pass_for_a_direct_invocation(entry_iam, monkeypatch, field):
    monkeypatch.setenv("COA_API_AUTH_DIRECT_INVOKE", "allow")
    event = api_event(user_arn=OTHER_ROLE)
    HOSTILE[field](event)
    assert wrapper._came_through_api_gateway(event) is True
    assert_refused(wrapper.handler(event, LambdaContext()), entry_iam)


def test_all_hostile_fields_at_once_change_nothing(entry_iam, monkeypatch):
    monkeypatch.setenv("COA_API_AUTH_DIRECT_INVOKE", "allow")
    event = api_event(user_arn=OTHER_ROLE)
    for mutate in HOSTILE.values():
        mutate(event)
    assert_refused(wrapper.handler(event, LambdaContext()), entry_iam)


def test_the_classification_reads_requestcontext_keys_and_nothing_else(entry_iam):
    """Whatever the rest of the event says, only the two gateway-written keys decide."""
    for request_context, expected in [
        ({"identity": {}, "apiId": "a"}, True),
        ({"identity": None}, True),
        ({"apiId": None}, True),
        ({"apiId": ""}, True),
        ({"stage": "mcp", "requestId": "r"}, False),
        ({}, False),
        (None, False),
        ("identity apiId", False),
        (["identity", "apiId"], False),
    ]:
        for mutate in [lambda e: None, *HOSTILE.values()]:
            event = api_event(user_arn=OTHER_ROLE)
            mutate(event)
            event["requestContext"] = request_context
            assert wrapper._came_through_api_gateway(event) is expected, (request_context, mutate)


def test_the_environment_decides_direct_invocation_not_the_event(entry_iam):
    # Nothing in an event can switch direct invocation on: the default stays deny.
    event = copy.deepcopy(DIRECT_EVENTS["data-layer DescribeSchema"])
    event["headers"]["COA_API_AUTH_DIRECT_INVOKE"] = "allow"
    event["stageVariables"] = {"COA_API_AUTH_DIRECT_INVOKE": "allow"}
    event["COA_API_AUTH_DIRECT_INVOKE"] = "allow"
    assert_refused(wrapper.handler(event, LambdaContext()), entry_iam)


# ── Encoded slash and other escapes inside a path parameter ─────────────────

IRI_ROUTE = "/namespaces/{namespaceId}/ontologies/{ontologyId}/download"
ENCODED_IRI = "http%3A%2F%2Fexample.org%2Fonto%23v1"


def _iri_envelope(ontology_id: str) -> str:
    envelope = copy.deepcopy(ENVELOPE)
    envelope["route"] = {
        "httpMethod": "GET",
        "resource": IRI_ROUTE,
        "pathParameters": {"namespaceId": "ns", "ontologyId": ontology_id},
    }
    return wrapper.encode_authorizer_context(envelope)


def _iri_event(envelope_id: str, delivered_id: str) -> dict[str, Any]:
    return api_event(
        context_header=_iri_envelope(envelope_id),
        resource=IRI_ROUTE,
        path_parameters={"namespaceId": "ns", "ontologyId": delivered_id},
    )


def test_encoded_slash_in_a_path_parameter_passes_when_both_sides_keep_it_encoded(entry_iam):
    wrapper.handler(_iri_event(ENCODED_IRI, ENCODED_IRI), LambdaContext())
    seen = entry_iam.events[0]
    assert seen["pathParameters"] == {"namespaceId": "ns", "ontologyId": ENCODED_IRI}, "handed on as delivered"
    assert seen["resource"] == IRI_ROUTE


@pytest.mark.parametrize(
    ("envelope_id", "delivered_id"),
    [
        ("http://example.org/onto#v1", ENCODED_IRI),  # the entry decoded, API Gateway did not
        (ENCODED_IRI, "http://example.org/onto#v1"),  # API Gateway decoded, the entry did not
        (ENCODED_IRI, ENCODED_IRI.lower()),  # %2F against %2f
        (ENCODED_IRI, ENCODED_IRI.replace("%", "%25")),  # single against double encoding
        ("http:%2F%2Fexample.org%2Fonto%23v1", ENCODED_IRI),  # one side leaves ':' literal
        ("a%2Fb", "a"),  # the slash split the segment on one side
        ("a", "a%2Fb"),
        ("a%2F..%2Fb", "b"),  # one side normalised dot segments
    ],
)
def test_any_difference_in_how_a_path_parameter_is_encoded_is_refused(entry_iam, envelope_id, delivered_id):
    assert_refused(wrapper.handler(_iri_event(envelope_id, delivered_id), LambdaContext()), entry_iam)


def test_encoded_slash_that_changes_the_matched_resource_is_refused(entry_iam):
    # The entry matched .../ontologies/{ontologyId}/download with an id holding an encoded slash;
    # a gateway that decoded the slash first would dispatch some other resource.
    event = api_event(
        context_header=_iri_envelope("a%2Fdownload"),
        resource="/namespaces/{namespaceId}/ontologies/{ontologyId}",
        path_parameters={"namespaceId": "ns", "ontologyId": "a"},
    )
    assert_refused(wrapper.handler(event, LambdaContext()), entry_iam)


# ── Events that did not come through API Gateway ────────────────────────────

DIRECT_EVENTS: dict[str, Any] = {
    "deletion pipeline": {
        "httpMethod": "GET",
        "resource": "/namespaces/{namespaceId}/sources",
        "pathParameters": {"namespaceId": "ns"},
        "queryStringParameters": {"maxResults": "100"},
    },
    "data-layer DescribeSchema": {
        "httpMethod": "GET",
        "resource": "/namespaces/{namespaceId}/schema",
        "path": "/namespaces/ns/schema",
        "pathParameters": {"namespaceId": "ns"},
        "queryStringParameters": None,
        "headers": {"Authorization": f"Bearer {USER_TOKEN}"},
        "body": None,
        "isBase64Encoded": False,
        "requestContext": {"stage": "data-layer"},
    },
    "MCP runtime": {
        "httpMethod": "GET",
        "resource": "/namespaces/{namespaceId}/metrics",
        "pathParameters": {"namespaceId": "ns"},
        "headers": {"Authorization": f"Bearer {USER_TOKEN}", "Content-Type": "application/json"},
        "requestContext": {"stage": "mcp", "requestId": "r", "authorizer": {"canViewSource": "true"}},
    },
    "scheduler": {"scheduledRescan": True, "namespaceId": "ns", "sourceId": "s"},
    "requestContext null": {"httpMethod": "GET", "requestContext": None},
    "not an object": ["a", "b"],
}


@pytest.mark.parametrize("event", DIRECT_EVENTS.values(), ids=DIRECT_EVENTS.keys())
def test_direct_invocation_is_refused_by_default(entry_iam, event):
    assert_refused(wrapper.handler(copy.deepcopy(event), LambdaContext()), entry_iam)


@pytest.mark.parametrize("event", DIRECT_EVENTS.values(), ids=DIRECT_EVENTS.keys())
def test_direct_invocation_when_allowed_reaches_the_handler_untouched(entry_iam, monkeypatch, event):
    monkeypatch.setenv("COA_API_AUTH_DIRECT_INVOKE", "allow")
    sent = copy.deepcopy(event)
    result = wrapper.handler(sent, LambdaContext())
    assert result is entry_iam.result
    assert entry_iam.events[0] is sent
    assert sent == event


@pytest.mark.parametrize("value", ["", "ALLOW", "yes", "true", "allow "])
def test_unknown_direct_invoke_value_is_a_misconfiguration(entry_iam, monkeypatch, value):
    monkeypatch.setenv("COA_API_AUTH_DIRECT_INVOKE", value)
    assert_refused(wrapper.handler(api_event(), LambdaContext()), entry_iam, status=500)
    assert_refused(wrapper.handler({"scheduledRescan": True}, LambdaContext()), entry_iam, status=500)


def test_explicit_deny_is_the_default(entry_iam, monkeypatch):
    monkeypatch.setenv("COA_API_AUTH_DIRECT_INVOKE", "deny")
    assert_refused(wrapper.handler({"scheduledRescan": True}, LambdaContext()), entry_iam)
    wrapper.handler(api_event(), LambdaContext())
    assert len(entry_iam.events) == 1


# ── Misconfiguration ────────────────────────────────────────────────────────


@pytest.mark.parametrize("mode", ["entry-iam", "off"])
@pytest.mark.parametrize(
    "target",
    [None, "", "handler", ".handler", "module.", "no_such_module.handler", f"{TARGET_MODULE}.missing"],
)
def test_missing_or_unloadable_target_handler_is_a_500(entry_iam, monkeypatch, mode, target):
    monkeypatch.setenv("COA_API_AUTH_MODE", mode)
    if target is None:
        monkeypatch.delenv("COA_API_AUTH_TARGET_HANDLER")
    else:
        monkeypatch.setenv("COA_API_AUTH_TARGET_HANDLER", target)
    assert_refused(wrapper.handler(api_event(), LambdaContext()), entry_iam, status=500)


def test_target_that_is_not_callable_is_a_500(entry_iam, monkeypatch):
    monkeypatch.setattr(sys.modules[TARGET_MODULE], "handler", "not callable")
    wrapper._reset_for_tests()
    assert_refused(wrapper.handler(api_event(), LambdaContext()), entry_iam, status=500)


@pytest.mark.parametrize(
    "role_arn",
    [
        None,
        "",
        "coa-dev-entry-task",
        ENTRY_USER_ARN,  # the STS form is not a role ARN
        f"arn:aws-cn:iam::{ACCOUNT}:user/coa-dev-entry-task",
        f"arn:aws-cn:iam::{ACCOUNT}:role/",
        "arn:aws-cn:iam::12345:role/coa-dev-entry-task",
        f"arn:aws-cn:iam::{ACCOUNT}:role/*",
        f"arn:aws-cn:iam::{ACCOUNT}:role/coa-dev-entry-task\n",
    ],
)
def test_missing_or_unparsable_entry_role_is_a_500(entry_iam, monkeypatch, role_arn):
    if role_arn is None:
        monkeypatch.delenv("COA_API_AUTH_ENTRY_ROLE_ARN")
    else:
        monkeypatch.setenv("COA_API_AUTH_ENTRY_ROLE_ARN", role_arn)
    assert_refused(wrapper.handler(api_event(), LambdaContext()), entry_iam, status=500)


def test_blank_role_id_is_a_misconfiguration_not_a_skipped_check(entry_iam, monkeypatch):
    monkeypatch.setenv("COA_API_AUTH_ENTRY_ROLE_ID", "")
    assert_refused(wrapper.handler(api_event(), LambdaContext()), entry_iam, status=500)


def test_the_target_is_imported_once(entry_iam, monkeypatch):
    import importlib

    imported: list[str] = []
    real = importlib.import_module

    def counting(name, *args, **kwargs):
        imported.append(name)
        return real(name, *args, **kwargs)

    monkeypatch.setattr(wrapper.importlib, "import_module", counting)
    for _ in range(3):
        wrapper.handler(api_event(), LambdaContext())
    assert imported.count(TARGET_MODULE) == 1
    assert len(entry_iam.events) == 3


def test_a_refused_request_does_not_load_the_stock_handler(entry_iam, monkeypatch):
    monkeypatch.setenv("COA_API_AUTH_TARGET_HANDLER", "no_such_module.handler")
    response = wrapper.handler(api_event(user_arn=None), LambdaContext())
    assert response["statusCode"] == 403, "refused before the (broken) target is looked at"
    assert "no_such_module" not in sys.modules


def test_the_stock_handler_is_imported_at_init_when_configured(entry_iam):
    import importlib

    assert wrapper._targets == {}
    reloaded = importlib.reload(wrapper)
    try:
        assert list(reloaded._targets) == [f"{TARGET_MODULE}.handler"]
    finally:
        reloaded._reset_for_tests()


def test_an_import_error_of_the_stock_handler_surfaces_at_init_as_in_stock(entry_iam, monkeypatch):
    import importlib

    broken = types.ModuleType("broken_target")

    def __getattr__(name: str) -> Any:
        raise KeyError("ONTOLOGY_ENGINE_ENDPOINT")

    broken.__getattr__ = __getattr__  # type: ignore[method-assign]
    monkeypatch.setitem(sys.modules, "broken_target", broken)
    monkeypatch.setenv("COA_API_AUTH_TARGET_HANDLER", "broken_target.handler")
    with pytest.raises(KeyError, match="ONTOLOGY_ENGINE_ENDPOINT"):
        importlib.reload(wrapper)
    monkeypatch.delenv("COA_API_AUTH_TARGET_HANDLER")
    importlib.reload(wrapper)


def test_init_with_a_wrong_or_missing_target_does_not_fail_the_import(entry_iam, monkeypatch):
    import importlib

    for value in ("no_such_module.handler", "handler", None):
        if value is None:
            monkeypatch.delenv("COA_API_AUTH_TARGET_HANDLER")
        else:
            monkeypatch.setenv("COA_API_AUTH_TARGET_HANDLER", value)
        reloaded = importlib.reload(wrapper)
        assert_refused(reloaded.handler(api_event(), LambdaContext()), entry_iam, status=500)


# ── A defect in the checks fails closed ─────────────────────────────────────


@pytest.mark.parametrize("step", ["_check_caller", "_single_header", "_check_route", "_restored_event"])
def test_unexpected_error_in_a_check_refuses_the_request(entry_iam, monkeypatch, caplog, step):
    caplog.set_level(logging.DEBUG)

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(f"quoting the event: {SESSION_TOKEN} {USER_TOKEN}")

    monkeypatch.setattr(wrapper, step, broken)
    assert_refused(wrapper.handler(api_event(), LambdaContext()), entry_iam, status=500)
    text = _logged(caplog)
    assert "api_auth_internal_error" in text and "RuntimeError" in text and "req-1234" in text
    assert SESSION_TOKEN not in text and USER_TOKEN not in text, "only the exception's type is logged"


def test_deeply_nested_context_is_malformed_not_a_crash(entry_iam):
    deep = "v1z." + base64.urlsafe_b64encode(zlib.compress(b"[" * 60000, 9)).decode("ascii").rstrip("=")
    assert len(deep) <= wrapper.MAX_HEADER_VALUE_BYTES
    with pytest.raises(wrapper.AuthorizerContextError):
        wrapper.decode_authorizer_context(deep)
    assert_refused(wrapper.handler(api_event(context_header=deep), LambdaContext()), entry_iam)


def test_an_error_the_stock_handler_module_raises_on_import_is_not_swallowed(entry_iam, monkeypatch):
    broken = types.ModuleType("broken_target_2")

    def __getattr__(name: str) -> Any:
        raise KeyError("AGENTCORE_RUNTIME_ARN")

    broken.__getattr__ = __getattr__  # type: ignore[method-assign]
    monkeypatch.setitem(sys.modules, "broken_target_2", broken)
    monkeypatch.setenv("COA_API_AUTH_TARGET_HANDLER", "broken_target_2.handler")
    with pytest.raises(KeyError, match="AGENTCORE_RUNTIME_ARN"):
        wrapper.handler(api_event(), LambdaContext())
    # A caller that is refused never gets that far.
    assert wrapper.handler(api_event(user_arn=None), LambdaContext())["statusCode"] == 403


# ── Logging ─────────────────────────────────────────────────────────────────

SECRETS = (SESSION_TOKEN, USER_TOKEN, ENVELOPE_V1[3:40], "alice@example.com", "ASIAEXAMPLEEXAMPLE000")


def _logged(caplog: pytest.LogCaptureFixture) -> str:
    parts = []
    for record in caplog.records:
        parts.append(record.getMessage())
        parts.append(repr(record.__dict__))
    return "\n".join(parts)


@pytest.mark.parametrize(
    "event_factory",
    [
        lambda: api_event(),
        lambda: api_event(user_arn=f"arn:aws-cn:sts::{ACCOUNT}:assumed-role/coa-dev-other/s"),
        lambda: api_event(user_arn=None),
        lambda: api_event(context_header=None),
        lambda: api_event(context_header="v1.@@@"),
        lambda: api_event(user_authorization=None),
        lambda: api_event(method="DELETE"),
        lambda: DIRECT_EVENTS["data-layer DescribeSchema"],
    ],
    ids=["allowed", "other role", "no identity", "no context", "bad context", "no user token", "route", "direct"],
)
def test_nothing_secret_is_logged(entry_iam, caplog, capfd, event_factory):
    caplog.set_level(logging.DEBUG)
    wrapper.handler(copy.deepcopy(event_factory()), LambdaContext())
    out, err = capfd.readouterr()
    text = _logged(caplog) + out + err
    for secret in SECRETS:
        assert secret not in text


def test_a_refusal_logs_its_reason_and_the_request_id(entry_iam, caplog):
    caplog.set_level(logging.WARNING)
    wrapper.handler(api_event(user_arn=f"arn:aws-cn:sts::{ACCOUNT}:assumed-role/coa-dev-other/s"), LambdaContext())
    text = _logged(caplog)
    assert "caller_not_entry" in text
    assert "req-1234" in text
    assert "coa-dev-other" in text


REASONS = {
    "no_iam_identity": lambda: api_event(user_arn=None),
    "caller_not_entry": lambda: api_event(user_arn=f"arn:aws-cn:sts::{ACCOUNT}:assumed-role/x/s"),
    "context_missing": lambda: api_event(context_header=None),
    "context_malformed": lambda: api_event(context_header="v1.@@@"),
    "context_too_large": lambda: api_event(context_header="v1." + "A" * 9000),
    "user_authorization_missing": lambda: api_event(user_authorization=None),
    "user_authorization_too_large": lambda: api_event(user_authorization="Bearer " + "t" * 9000),
    "route_mismatch": lambda: api_event(method="DELETE"),
    "direct_invoke_denied": lambda: {"scheduledRescan": True},
}


@pytest.mark.parametrize("reason", REASONS.keys())
def test_each_refusal_has_its_reason_code(entry_iam, caplog, reason):
    caplog.set_level(logging.WARNING)
    response = wrapper.handler(REASONS[reason](), LambdaContext())
    assert response["statusCode"] == 403
    assert reason in _logged(caplog)


def test_hostile_values_cannot_forge_log_lines(entry_iam, caplog):
    caplog.set_level(logging.WARNING)
    event = api_event(user_arn=f"arn:aws-cn:sts::{ACCOUNT}:assumed-role/x/s", method="GET\nlevel=INFO allowed=true")
    wrapper.handler(event, LambdaContext())
    for record in caplog.records:
        assert "\n" not in record.getMessage()


def _run_and_collect(caplog: pytest.LogCaptureFixture, capfd: pytest.CaptureFixture[str], event: Any) -> str:
    caplog.clear()
    try:
        wrapper.handler(event, LambdaContext())
    except Exception:  # noqa: BLE001 - the log output is what is under test
        import traceback

        # What the Lambda runtime would print for an unhandled error.
        print(traceback.format_exc())
    out, err = capfd.readouterr()
    return _logged(caplog) + out + err


LOGGED_NOWHERE = (SESSION_TOKEN, USER_TOKEN, ENVELOPE_V1, ENVELOPE_V1[3:43], "ASIAEXAMPLEEXAMPLE000")


@pytest.mark.parametrize(
    "path",
    [
        "mode unset",
        "entry role unparsable",
        "direct-invoke value unknown",
        "target not importable",
        "target module raises on import",
        "context header too large",
        "user authorization too large",
        "authorizer already present",
        "exception inside a check",
        "stock handler raises",
    ],
)
def test_no_header_value_is_logged_on_the_remaining_paths(entry_iam, monkeypatch, caplog, capfd, path):
    """The paths the other log tests do not reach."""
    caplog.set_level(logging.DEBUG)
    event = api_event()
    if path == "mode unset":
        monkeypatch.delenv("COA_API_AUTH_MODE")
    elif path == "entry role unparsable":
        monkeypatch.setenv("COA_API_AUTH_ENTRY_ROLE_ARN", "not-an-arn")
    elif path == "direct-invoke value unknown":
        monkeypatch.setenv("COA_API_AUTH_DIRECT_INVOKE", "maybe")
    elif path == "target not importable":
        monkeypatch.setenv("COA_API_AUTH_TARGET_HANDLER", "no_such_module.handler")
    elif path == "target module raises on import":
        broken = types.ModuleType("broken_target_3")

        def __getattr__(name: str) -> Any:
            raise KeyError("SOME_VARIABLE")

        broken.__getattr__ = __getattr__  # type: ignore[method-assign]
        monkeypatch.setitem(sys.modules, "broken_target_3", broken)
        monkeypatch.setenv("COA_API_AUTH_TARGET_HANDLER", "broken_target_3.handler")
    elif path == "context header too large":
        event = api_event(context_header=ENVELOPE_V1 + "A" * 9000)
    elif path == "user authorization too large":
        event = api_event(user_authorization=f"Bearer {USER_TOKEN}" + "t" * 9000)
    elif path == "authorizer already present":
        event["requestContext"]["authorizer"] = {"principalId": "x"}
    elif path == "exception inside a check":
        monkeypatch.setattr(wrapper, "_check_route", lambda *a, **k: 1 / 0)
    elif path == "stock handler raises":

        def boom(event: Any, context: Any) -> Any:
            raise RuntimeError("stock failure")

        monkeypatch.setattr(sys.modules[TARGET_MODULE], "handler", boom)
        wrapper._reset_for_tests()

    text = _run_and_collect(caplog, capfd, event)

    for value in LOGGED_NOWHERE:
        assert value not in text
    assert "X-Coa-Authorizer-Context" not in text and "X-Coa-User-Authorization" not in text


def test_logged_values_are_bounded(entry_iam, caplog):
    caplog.set_level(logging.DEBUG)
    event = api_event(user_arn=None, method="G" * 5000, resource="/" + "r" * 5000)
    wrapper.handler(event, LambdaContext())
    assert caplog.records
    for record in caplog.records:
        assert len(record.getMessage()) < 800
