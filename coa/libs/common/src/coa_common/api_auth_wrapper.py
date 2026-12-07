# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Lambda entry point that stands in for the API Gateway Lambda authorizer.

Where API Gateway can only serve ``AWS_IAM`` methods, the unified entry authenticates
the user by invoking the stock authorizer Lambda itself, calls the private API with
SigV4, and passes the authorizer's result in a request header. This module is the
handler of each integration Lambda in that deployment: it checks that the caller API
Gateway authenticated is the entry role, restores ``requestContext.authorizer`` and the
user's ``Authorization`` header, and calls the stock handler named by
``COA_API_AUTH_TARGET_HANDLER``. Handlers and bundles are unchanged.

A deployment that does not point a Lambda's handler here is not affected by this
module. Contract: ``docs/cn/interfaces/api-auth.md``.
"""

from __future__ import annotations

import base64
import binascii
import importlib
import json
import logging
import os
import re
import zlib
from collections.abc import Callable, Mapping
from typing import Any, NamedTuple

logger = logging.getLogger(__name__)

CONTEXT_HEADER = "X-Coa-Authorizer-Context"
USER_AUTHORIZATION_HEADER = "X-Coa-User-Authorization"

# One header of 16 000 bytes and two of 8 000 reached a Lambda intact; 20 000 was refused
# ("HTTP header is larger than 20480 bytes"). Two headers of this size plus the caller's
# session token stay under 20 480 whether that counts one header or the whole block.
MAX_HEADER_VALUE_BYTES = 8192
# Upper bound of the decoded envelope, so a compressed value cannot expand without limit.
MAX_ENVELOPE_BYTES = 65536

MODE_ENV = "COA_API_AUTH_MODE"
TARGET_HANDLER_ENV = "COA_API_AUTH_TARGET_HANDLER"
ENTRY_ROLE_ARN_ENV = "COA_API_AUTH_ENTRY_ROLE_ARN"
ENTRY_ROLE_ID_ENV = "COA_API_AUTH_ENTRY_ROLE_ID"
DIRECT_INVOKE_ENV = "COA_API_AUTH_DIRECT_INVOKE"

MODE_ENTRY_IAM = "entry-iam"
MODE_OFF = "off"

_SCHEME_PLAIN = "v1"
_SCHEME_COMPRESSED = "v1z"
_BASE64URL_RE = re.compile(r"[A-Za-z0-9_-]+")
_METHOD_RE = re.compile(r"[A-Z]+")
# IAM names: letters, digits and ``+=,.@_-``. The role path is not part of the STS form.
_NAME = r"[A-Za-z0-9+=,.@_-]+"
_ROLE_ARN_RE = re.compile(rf"arn:([a-z0-9-]+):iam::(\d{{12}}):role/(?:{_NAME}/)*({_NAME})")
_ASSUMED_ROLE_ARN_RE = re.compile(rf"arn:([a-z0-9-]+):sts::(\d{{12}}):assumed-role/({_NAME})/{_NAME}")
_ROLE_ID_RE = re.compile(r"[A-Z0-9]+")
_ENVELOPE_KEYS = frozenset({"principalId", "context", "route"})
_ROUTE_KEYS = frozenset({"httpMethod", "resource", "pathParameters"})
_LATENCY_KEY = "integrationLatency"
# Removed before the stock handler sees the event: the stock event has none of them, and
# the last one is the calling role's session token.
_STRIPPED_HEADERS = frozenset({CONTEXT_HEADER.lower(), USER_AUTHORIZATION_HEADER.lower(), "x-amz-security-token"})
_RESPONSE_HEADERS = {"Content-Type": "application/json", "Cache-Control": "no-store"}

LambdaHandler = Callable[[Any, Any], Any]


class AuthorizerContextError(ValueError):
    """The header value is not a well-formed authorizer-context envelope."""


class AuthorizerContextTooLargeError(AuthorizerContextError):
    """The envelope does not fit the header, or expands beyond the envelope limit."""


class _Misconfigured(Exception):
    """An environment variable of this module is missing or invalid."""


class _TargetImportError(Exception):
    """The stock handler's module raised while being imported; ``__cause__`` is its error."""


class _Refused(Exception):
    """The request is refused; the argument is the reason code that gets logged."""


class _EntryRole(NamedTuple):
    partition: str
    account: str
    name: str


# ── The envelope ────────────────────────────────────────────────────────────


def _is_string_map(value: Any) -> bool:
    return isinstance(value, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in value.items())


def _validate_envelope(envelope: Any) -> dict[str, Any]:
    """Return ``envelope`` if it has exactly the contract's shape, else raise."""
    if not isinstance(envelope, dict):
        raise AuthorizerContextError("envelope is not an object")
    keys = set(envelope)
    if not keys >= _ENVELOPE_KEYS or not keys <= _ENVELOPE_KEYS | {_LATENCY_KEY}:
        raise AuthorizerContextError("envelope members")
    principal = envelope["principalId"]
    if not isinstance(principal, str) or not principal:
        raise AuthorizerContextError("principalId")
    context = envelope["context"]
    if not _is_string_map(context) or "principalId" in context:
        raise AuthorizerContextError("context")
    route = envelope["route"]
    if not isinstance(route, dict) or set(route) != _ROUTE_KEYS:
        raise AuthorizerContextError("route")
    method, resource = route["httpMethod"], route["resource"]
    if not isinstance(method, str) or not _METHOD_RE.fullmatch(method):
        raise AuthorizerContextError("route.httpMethod")
    if not isinstance(resource, str) or not resource:
        raise AuthorizerContextError("route.resource")
    if not _is_string_map(route["pathParameters"]):
        raise AuthorizerContextError("route.pathParameters")
    if _LATENCY_KEY in envelope:
        latency = envelope[_LATENCY_KEY]
        if isinstance(latency, bool) or not isinstance(latency, int) or latency < 0:
            raise AuthorizerContextError(_LATENCY_KEY)
    return envelope


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def encode_authorizer_context(envelope: dict[str, Any]) -> str:
    """Encode an envelope as the value of ``X-Coa-Authorizer-Context``.

    Plain form when it fits the header limit, the compressed form otherwise;
    :class:`AuthorizerContextTooLargeError` when neither fits. Nothing is truncated: the
    caller must refuse the request rather than send a shortened context.
    """
    raw = json.dumps(_validate_envelope(envelope), separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(raw) > MAX_ENVELOPE_BYTES:
        raise AuthorizerContextTooLargeError("envelope exceeds the envelope limit")
    plain = f"{_SCHEME_PLAIN}.{_b64url(raw)}"
    if len(plain) <= MAX_HEADER_VALUE_BYTES:
        return plain
    compressed = f"{_SCHEME_COMPRESSED}.{_b64url(zlib.compress(raw, 9))}"
    if len(compressed) <= MAX_HEADER_VALUE_BYTES:
        return compressed
    raise AuthorizerContextTooLargeError("envelope does not fit the header")


def _inflate(data: bytes) -> bytes:
    inflater = zlib.decompressobj()
    try:
        raw = inflater.decompress(data, MAX_ENVELOPE_BYTES + 1)
    except zlib.error as exc:
        raise AuthorizerContextError("compressed payload") from exc
    if len(raw) > MAX_ENVELOPE_BYTES or inflater.unconsumed_tail:
        raise AuthorizerContextTooLargeError("envelope exceeds the envelope limit")
    if not inflater.eof or inflater.unused_data:
        raise AuthorizerContextError("compressed payload")
    return raw


def decode_authorizer_context(value: str) -> dict[str, Any]:
    """Decode and validate a header value; raise :class:`AuthorizerContextError` if it is not one."""
    if not isinstance(value, str):
        raise AuthorizerContextError("not a string")
    if len(value.encode("utf-8", "surrogatepass")) > MAX_HEADER_VALUE_BYTES:
        raise AuthorizerContextTooLargeError("header value exceeds the header limit")
    scheme, separator, payload = value.partition(".")
    if not separator or scheme not in (_SCHEME_PLAIN, _SCHEME_COMPRESSED):
        raise AuthorizerContextError("scheme")
    if not _BASE64URL_RE.fullmatch(payload):
        raise AuthorizerContextError("payload alphabet")
    try:
        raw = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
    except (binascii.Error, ValueError) as exc:
        raise AuthorizerContextError("payload") from exc
    if scheme == _SCHEME_COMPRESSED:
        raw = _inflate(raw)
    try:
        envelope = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        # RecursionError: JSON nested deeper than the interpreter's limit.
        raise AuthorizerContextError("not JSON") from exc
    return _validate_envelope(envelope)


# ── Configuration ───────────────────────────────────────────────────────────

_targets: dict[str, LambdaHandler] = {}


def _reset_for_tests() -> None:
    _targets.clear()


def _load_target() -> LambdaHandler:
    """The stock handler named by ``COA_API_AUTH_TARGET_HANDLER`` (imported once)."""
    spec = os.environ.get(TARGET_HANDLER_ENV, "")
    cached = _targets.get(spec)
    if cached is not None:
        return cached
    module_name, _, attribute = spec.rpartition(".")
    if not module_name or not attribute:
        raise _Misconfigured(TARGET_HANDLER_ENV)
    try:
        target = getattr(importlib.import_module(module_name), attribute)
    except (ImportError, AttributeError) as exc:
        logger.exception("api_auth_target_import_failed")
        raise _Misconfigured(TARGET_HANDLER_ENV) from exc
    except Exception as exc:
        raise _TargetImportError from exc
    if not callable(target):
        raise _Misconfigured(TARGET_HANDLER_ENV)
    _targets[spec] = target
    return target


def _preload_target() -> None:
    """Import the stock handler during the Lambda init phase, as a stock deployment does.

    An error the handler module raises on import surfaces at init, as in stock. A
    missing or wrong variable is reported per invocation by :func:`handler` instead.
    """
    if os.environ.get(TARGET_HANDLER_ENV):
        try:
            _load_target()
        except _Misconfigured:
            pass  # reported per invocation by handler()
        except _TargetImportError as exc:
            raise exc.__cause__ from None  # type: ignore[misc]


def _entry_role() -> _EntryRole:
    match = _ROLE_ARN_RE.fullmatch(os.environ.get(ENTRY_ROLE_ARN_ENV, ""))
    if match is None:
        raise _Misconfigured(ENTRY_ROLE_ARN_ENV)
    return _EntryRole(*match.groups())


def _entry_role_id() -> str | None:
    role_id = os.environ.get(ENTRY_ROLE_ID_ENV)
    if role_id is None:
        return None
    if not _ROLE_ID_RE.fullmatch(role_id):
        raise _Misconfigured(ENTRY_ROLE_ID_ENV)
    return role_id


def _direct_invoke_allowed() -> bool:
    value = os.environ.get(DIRECT_INVOKE_ENV, "deny")
    if value not in ("allow", "deny"):
        raise _Misconfigured(DIRECT_INVOKE_ENV)
    return value == "allow"


# ── Checks ──────────────────────────────────────────────────────────────────


def _came_through_api_gateway(event: Any) -> bool:
    """Whether API Gateway built this event.

    A Lambda proxy integration always writes ``requestContext.identity`` and
    ``requestContext.apiId``, and a caller of the API cannot remove them. An event with
    neither was handed to ``lambda:InvokeFunction`` directly.
    """
    if not isinstance(event, dict):
        return False
    request_context = event.get("requestContext")
    return isinstance(request_context, dict) and ("identity" in request_context or "apiId" in request_context)


def _check_caller(request_context: dict[str, Any], role: _EntryRole, role_id: str | None) -> None:
    """The caller API Gateway authenticated must be the entry role.

    Only ``requestContext.identity`` counts: the caller cannot write it. Headers,
    ``x-amzn-*`` included, are the caller's and are not read here.
    """
    identity = request_context.get("identity")
    if not isinstance(identity, dict):
        raise _Refused("no_iam_identity")
    user_arn = identity.get("userArn")
    if not isinstance(user_arn, str) or not user_arn:
        raise _Refused("no_iam_identity")
    match = _ASSUMED_ROLE_ARN_RE.fullmatch(user_arn)
    if match is None:
        raise _Refused("caller_not_entry")
    if _EntryRole(*match.groups()) != role:
        raise _Refused("caller_not_entry", match.group(3))
    if role_id is not None:
        caller = identity.get("caller")
        if not isinstance(caller, str) or not caller.startswith(f"{role_id}:") or len(caller) <= len(role_id) + 1:
            raise _Refused("caller_not_entry", match.group(3))


def _single_header(event: dict[str, Any], name: str, reason: str) -> str:
    """The one value of header ``name``, looked up case-insensitively in both header maps."""
    wanted = name.lower()
    headers = event.get("headers")
    if not isinstance(headers, dict):
        raise _Refused(f"{reason}_missing")
    single = [value for key, value in headers.items() if isinstance(key, str) and key.lower() == wanted]
    multi_map = event.get("multiValueHeaders")
    multi: list[Any] = []
    if isinstance(multi_map, dict):
        for key, values in multi_map.items():
            if isinstance(key, str) and key.lower() == wanted:
                multi.extend(values if isinstance(values, list) else [values])
    if not single and not multi:
        raise _Refused(f"{reason}_missing")
    if len(single) > 1 or len(multi) > 1 or (single and multi and single[0] != multi[0]):
        raise _Refused(f"{reason}_duplicated")
    value = single[0] if single else multi[0]
    if not isinstance(value, str) or not value.strip():
        raise _Refused(f"{reason}_missing")
    if len(value.encode("utf-8", "surrogatepass")) > MAX_HEADER_VALUE_BYTES:
        raise _Refused(f"{reason}_too_large")
    return value


def _decode_context(value: str) -> dict[str, Any]:
    try:
        return decode_authorizer_context(value)
    except AuthorizerContextTooLargeError as exc:
        raise _Refused("context_too_large") from exc
    except AuthorizerContextError as exc:
        raise _Refused("context_malformed") from exc


def _check_route(event: dict[str, Any], route: dict[str, Any]) -> None:
    """The decision in the envelope must be for the route API Gateway dispatched."""
    dispatched = {
        "httpMethod": event.get("httpMethod"),
        "resource": event.get("resource"),
        "pathParameters": event.get("pathParameters") or {},
    }
    if dispatched != route:
        raise _Refused("route_mismatch")


def _without(headers: Any, authorization: Any) -> Any:
    """A copy of a header map with the transport headers removed and ``Authorization`` set."""
    if not isinstance(headers, dict):
        return headers
    kept = {
        key: value
        for key, value in headers.items()
        if not isinstance(key, str) or (key.lower() not in _STRIPPED_HEADERS and key.lower() != "authorization")
    }
    kept["Authorization"] = authorization
    return kept


def _restored_event(event: dict[str, Any], envelope: dict[str, Any], user_authorization: str) -> dict[str, Any]:
    """The event as a handler behind the stock Lambda authorizer would receive it."""
    authorizer: dict[str, Any] = {**envelope["context"], "principalId": envelope["principalId"]}
    if _LATENCY_KEY in envelope:
        authorizer[_LATENCY_KEY] = envelope[_LATENCY_KEY]
    restored = dict(event)
    restored["requestContext"] = {**event["requestContext"], "authorizer": authorizer}
    restored["headers"] = _without(event.get("headers"), user_authorization)
    restored["multiValueHeaders"] = _without(event.get("multiValueHeaders"), [user_authorization])
    return restored


def _authorize(event: Any) -> Any:
    """Return the event to hand to the stock handler, or raise ``_Refused`` / ``_Misconfigured``."""
    role = _entry_role()
    role_id = _entry_role_id()
    direct_allowed = _direct_invoke_allowed()
    if not _came_through_api_gateway(event):
        if not direct_allowed:
            raise _Refused("direct_invoke_denied")
        return event
    request_context = event["requestContext"]
    if "authorizer" in request_context:
        raise _Refused("unexpected_authorizer")
    _check_caller(request_context, role, role_id)
    envelope = _decode_context(_single_header(event, CONTEXT_HEADER, "context"))
    user_authorization = _single_header(event, USER_AUTHORIZATION_HEADER, "user_authorization")
    _check_route(event, envelope["route"])
    return _restored_event(event, envelope, user_authorization)


# ── Entry point ─────────────────────────────────────────────────────────────


def _response(status: int, message: str) -> dict[str, Any]:
    return {"statusCode": status, "headers": dict(_RESPONSE_HEADERS), "body": json.dumps({"message": message})}


def _safe(value: Any) -> str:
    """A value for a log line: bounded, one line, never a header or a token."""
    return repr(value)[:200] if isinstance(value, str) else type(value).__name__


def _log_refusal(reason: str, detail: str | None, event: Any, context: Any) -> None:
    fields: Mapping[str, Any] = event if isinstance(event, dict) else {}
    logger.warning(
        "api_auth_refused reason=%s request_id=%s method=%s resource=%s seen_role=%s",
        reason,
        _safe(getattr(context, "aws_request_id", None)),
        _safe(fields.get("httpMethod")),
        _safe(fields.get("resource")),
        _safe(detail),
    )


def handler(event: Any, context: Any) -> Any:
    """Lambda handler: authenticate the entry, restore the authorizer context, call the stock handler."""
    try:
        mode = os.environ.get(MODE_ENV)
        if mode not in (MODE_ENTRY_IAM, MODE_OFF):
            raise _Misconfigured(MODE_ENV)
        if mode == MODE_ENTRY_IAM:
            event = _authorize(event)
        target = _load_target()
    except _Misconfigured as exc:
        logger.error("api_auth_misconfigured variable=%s", exc.args[0])
        return _response(500, "Internal server error")
    except _Refused as exc:
        _log_refusal(exc.args[0], exc.args[1] if len(exc.args) > 1 else None, event, context)
        return _response(403, "Forbidden")
    except _TargetImportError as exc:
        # The stock handler's module failed while importing, as it would at init in a
        # stock deployment: let the Lambda runtime report it.
        raise exc.__cause__ from None  # type: ignore[misc]
    except Exception as exc:
        # A defect in the checks must not let a request through. Only the exception's
        # type is logged: its message could quote the event.
        logger.error(
            "api_auth_internal_error type=%s request_id=%s",
            type(exc).__name__,
            _safe(getattr(context, "aws_request_id", None)),
        )
        return _response(500, "Internal server error")
    return target(event, context)


_preload_target()
