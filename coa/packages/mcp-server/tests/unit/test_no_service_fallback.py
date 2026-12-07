# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""More tests of the rule that there is no service fallback.

The rule: on a service
runtime a data call is carried out as the person it is made for, or not at all - there is no
fallback to the service principal. Other tests show each way a token can be wrong
on ``query``; this file asks the same of EVERY tool, with the worst case set up around it:
the service principal holds its role on the pinned namespace, the user's group holds one too,
and the caller states every reason it can think of for having nobody.

One deployment per test: the real MCP transport, the real service tools, the real verifier,
the stock tools and the real grant resolver. Only what lies behind them is recorded instead
of called: serve (four tools) and the two functions (``list_metrics``, ``describe_schema``).
"""

from __future__ import annotations

import time
from typing import Any

import pytest
import structlog
from coa_mcp import server
from coa_mcp.end_user import CALLER_REF_META_KEY, USER_TOKEN_META_KEY
from coa_mcp.service_tools import TOOL_NAMES

from tests.unit.test_end_user_identity import (
    EMAIL,
    NS,
    OTHER_EMAIL,
    OTHER_SUBJECT,
    SUBJECT,
    _audit,
    _Deployment,
    _meta,
    _service_grant,
    deployment,  # noqa: F401 - fixture
    idp,  # noqa: F401 - fixture
)

pytestmark = pytest.mark.unit

HANDSHAKE_CLIENT = {"name": "reviewer", "version": "1"}
ARGUMENTS: dict[str, dict[str, Any]] = {
    "list_metrics": {},
    "describe_schema": {},
    "query": {"query": "total paid orders"},
    "translate_sparql": {"query": "orders"},
    "rag_retrieval": {"query": "orders"},
    "graph_traversal": {"startUri": "urn:x"},
}


@pytest.fixture
def world(deployment: _Deployment, monkeypatch: pytest.MonkeyPatch) -> _Deployment:  # noqa: F811
    """Everybody but the caller may read: the service principal, the delegated user, the user's group."""
    deployment.grants = {
        **_service_grant(),
        f"email:{EMAIL}": {"resource_roles": [{"role": "ontology-analyst", "resourceUID": NS}]},
        "group:launchpad-users": {"resource_roles": [{"role": "ontology-analyst", "resourceUID": NS}]},
    }
    functions: list[dict[str, Any]] = []

    class _Functions:
        async def invoke_api(self, **request: Any) -> dict[str, Any]:
            functions.append(request)
            return {"metrics": [], "classes": []}

    monkeypatch.setattr(server, "_get_lambda_client", lambda: _Functions())
    deployment.functions = functions  # type: ignore[attr-defined]
    return deployment


def _nothing_was_read(world: _Deployment) -> None:
    assert world.serve.calls == []
    assert world.functions == []  # type: ignore[attr-defined]


def test_the_six_tools_are_all_there_is() -> None:
    assert set(ARGUMENTS) == set(TOOL_NAMES)


# What a caller can send instead of a person's token. Each is (label, _meta builder, the code read back).
def _no_meta(_: _Deployment) -> Any:
    return None


def _only_a_reference(_: _Deployment) -> Any:
    return {CALLER_REF_META_KEY: {"agentId": "agt1f3c", "userSub": SUBJECT, "noUserReason": "system_task"}}


def _a_reference_that_claims_to_be_the_service(_: _Deployment) -> Any:
    return {CALLER_REF_META_KEY: {"agentId": "hub", "entry": "service", "noUserReason": "service_identity"}}


def _the_key_with_nothing_in_it(_: _Deployment) -> Any:
    return {USER_TOKEN_META_KEY: None, CALLER_REF_META_KEY: {"userSub": SUBJECT}}


def _expired(world: _Deployment) -> Any:
    now = int(time.time())
    return _meta(world.idp.delegated_token(iat=now - 1000, exp=now - 100))


def _for_the_web_application(world: _Deployment) -> Any:
    return _meta(world.idp.delegated_token(aud="coa-web"))


def _the_service_principals_own_audience(world: _Deployment) -> Any:
    return _meta(world.idp.delegated_token(aud="coa-mcp-service"))


def _from_another_issuer(world: _Deployment) -> Any:
    return _meta(world.idp.delegated_token(iss="https://203.0.113.9:8443/realms/elsewhere"))


def _signed_by_another_key(world: _Deployment) -> Any:
    now = int(time.time())
    return _meta(
        world.idp.token_signed_by_another_key(
            aud="coa-mcp-delegated", azp="launchpad-web", sub=SUBJECT, email=EMAIL, iat=now, exp=now + 900
        )
    )


def _somebody_elses_token_under_this_users_name(world: _Deployment) -> Any:
    return _meta(world.idp.delegated_token(sub=OTHER_SUBJECT, email=OTHER_EMAIL), user_sub=SUBJECT)


def _a_disabled_user(world: _Deployment) -> Any:
    world.idp.inactive_subjects.add(SUBJECT)
    return _meta(world.idp.delegated_token())


NOT_A_PERSON = [
    ("no _meta", _no_meta, "no_user"),
    ("a reference and a stated reason", _only_a_reference, "no_user"),
    ("a reference that says it is the service", _a_reference_that_claims_to_be_the_service, "no_user"),
    ("the key holding null", _the_key_with_nothing_in_it, "token_malformed"),
    ("expired", _expired, "token_expired"),
    ("for the web application", _for_the_web_application, "token_audience"),
    ("the service principal's audience", _the_service_principals_own_audience, "token_audience"),
    ("another issuer", _from_another_issuer, "token_invalid"),
    ("another key", _signed_by_another_key, "token_invalid"),
    ("another user's token", _somebody_elses_token_under_this_users_name, "caller_ref_mismatch"),
    ("a disabled user", _a_disabled_user, "user_inactive"),
]


@pytest.mark.parametrize("tool", sorted(ARGUMENTS))
@pytest.mark.parametrize(("label", "build", "code"), NOT_A_PERSON, ids=[row[0] for row in NOT_A_PERSON])
def test_no_tool_reads_anything_for_a_call_that_is_not_a_persons(
    world: _Deployment, tool: str, label: str, build: Any, code: str
) -> None:
    """Six tools, eleven ways of not being a person, the service principal granted throughout."""
    with structlog.testing.capture_logs() as logs:
        is_error, text = world.call(tool, ARGUMENTS[tool], build(world))
    assert is_error, (tool, label, text)
    assert f"coa.identity.{code}: " in text, (tool, label, text)
    _nothing_was_read(world)
    # no grant was looked up for anybody: not the user's, and not the service principal's
    assert world.lookups == [], (tool, label)
    (line,) = _audit(logs)
    assert (line["tool"], line["outcome"]) == (tool, "refused")
    assert (line["identity"], line["end_user"], line["end_user_email"]) == (None, None, None)


@pytest.mark.parametrize("tool", sorted(ARGUMENTS))
def test_a_person_without_a_grant_gets_nothing_from_the_grants_of_others(world: _Deployment, tool: str) -> None:
    """A valid token of somebody who holds nothing here: refused as that person, on every
    tool - while the service principal and another user hold roles on the same namespace."""
    token = world.idp.delegated_token(sub=OTHER_SUBJECT, email=OTHER_EMAIL, groups=[])
    world.grants.pop("group:launchpad-users")
    with structlog.testing.capture_logs() as logs:
        is_error, text = world.call(tool, ARGUMENTS[tool], _meta(token, user_sub=OTHER_SUBJECT))
    assert is_error and "coa.identity.not_authorized: " in text, (tool, text)
    _nothing_was_read(world)
    # the one lookup was for the person the token names
    assert [(seen["user_id"], seen["email"]) for seen in world.lookups] == [(OTHER_SUBJECT, OTHER_EMAIL)]
    (line,) = _audit(logs)
    assert (line["outcome"], line["reason"], line["identity"], line["end_user"]) == (
        "refused",
        "no_grant",
        "user",
        OTHER_SUBJECT,
    )


def test_the_listing_and_the_handshake_answer_nobody_with_data(world: _Deployment) -> None:
    """``initialize`` and ``tools/list`` are answered without a token (a gateway synchronises
    its target with them): they carry the six tools' names and schemas and nothing of a
    namespace - no grant is looked up, serve and the functions are not called."""
    world.call("list_metrics", {}, None)  # starts the transport; refused, as above
    world.lookups.clear()
    client = world._client
    assert client is not None
    headers = {"Accept": "application/json, text/event-stream"}
    for request_id, method, params in (
        (901, "initialize", {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": HANDSHAKE_CLIENT}),
        (902, "tools/list", {}),
    ):
        response = client.post(
            "/mcp", json={"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}, headers=headers
        )
        assert response.status_code == 200, (method, response.text)
        assert NS not in response.text
    _nothing_was_read(world)
    assert world.lookups == []
