# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The service runtime's tools: order of the checks, what reaches the stock tools, the audit line, and what the
server does differently in service mode. The stock tools are fakes here unless a test says otherwise."""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import structlog
from coa_mcp import server, service_mode, service_tools
from coa_mcp.auth.claims import CallerIdentity
from coa_mcp.auth.grant_resolver import GrantDeniedError, GrantResolutionError, ResolvedProfile
from coa_mcp.clients import context_manager
from coa_mcp.clients.context_manager import (
    RETRY_HINT,
    RUNTIME_SESSION_HEADER,
    TIMEOUT_HINT,
    ContextManagerClient,
    ContextManagerDeniedError,
    ContextManagerError,
    derive_runtime_session_id,
)
from coa_mcp.clients.lambda_client import LambdaApiError, LambdaInvokeError
from coa_mcp.end_user import (
    CALLER_REF_META_KEY,
    CallIdentity,
    EndUser,
    EndUserVerifier,
    caller_ref_of,
    current_call_identity,
)
from coa_mcp.service_mode import NO_NAMESPACE_MESSAGE, ServiceConfig, ServiceControl, ServiceRefusal
from coa_mcp.service_tools import LIST_TOOL, SERVICE_TOOL_NAMES, TOOL_NAMES, ServiceFastMCP, register_service_tools
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from .test_server import _FakeRequest, _FakeRequestContext

pytestmark = pytest.mark.unit

PRINCIPAL = "6f1c2a4e-0000-4000-8000-00000000abcd"
NS = "1111aaaa-2222-4333-8444-555555555555"
NOT_AUTHORIZED_TEXT = (
    "coa.identity.not_authorized: the user may not do this in this data domain. "
    "The data domain is open to agents; what this user may do in it is decided by the user's grant, "
    "which its owner gives or changes on its Permissions page in the console"
)
USER_SUB = "0a1b2c3d-0000-4000-8000-00000000cafe"
USER_EMAIL = "pat@example.com"
OTHER_NS = "99999999-2222-4333-8444-555555555555"
STOCK_SCHEMAS = Path(__file__).parent / "data" / "stock_tool_schemas.json"
# What a service runtime publishes without ``defaultIncludeProperties``: taken from
# server.py started in service mode.
SERVICE_SCHEMAS = Path(__file__).parent / "data" / "service_tool_schemas.json"
INCLUDE_PROPERTIES_ENV = "MCP_SERVICE_DEFAULT_INCLUDE_PROPERTIES"
SERVICE_ENV = {
    "MCP_SERVICE_PRINCIPAL": PRINCIPAL,
    "MCP_SERVICE_RATE_TABLE": "coa-dev-mcp-service-calls",
    "MCP_SERVICE_RUNTIME_ARN_PARAMETER": "/coa/mcp/service/launchpad/runtime-arn",
    "MCP_SERVICE_RUNTIME_NAME": "coa_dev_mcp_svc_launchpad",
    "MCP_SERVICE_CA_PARAMETER": "/coa/dev/entry/ca-certificate",
    "MCP_SERVICE_USER_ISSUER": "https://192.0.2.10:8443/idp/realms/coa",
    "MCP_SERVICE_USER_JWKS_URI": "http://idp.coa.local:8081/idp/realms/coa/protocol/openid-connect/certs",
    "MCP_SERVICE_USER_USERINFO_URL": "https://192.0.2.10:8443/idp/realms/coa/protocol/openid-connect/userinfo",
    "MCP_SERVICE_USER_AUDIENCE": "coa-mcp-delegated",
    "MCP_SERVICE_USER_AUTHORIZED_PARTIES": "launchpad-web",
}


def _config(**overrides: Any) -> ServiceConfig:
    values: dict[str, Any] = {
        "principal": PRINCIPAL,
        "table_name": SERVICE_ENV["MCP_SERVICE_RATE_TABLE"],
        "runtime_arn_parameter": SERVICE_ENV["MCP_SERVICE_RUNTIME_ARN_PARAMETER"],
        "runtime_name": SERVICE_ENV["MCP_SERVICE_RUNTIME_NAME"],
        "ca_parameter": SERVICE_ENV["MCP_SERVICE_CA_PARAMETER"],
        "user_issuer": SERVICE_ENV["MCP_SERVICE_USER_ISSUER"],
        "user_userinfo_url": SERVICE_ENV["MCP_SERVICE_USER_USERINFO_URL"],
        "user_audience": SERVICE_ENV["MCP_SERVICE_USER_AUDIENCE"],
        "user_authorized_parties": (SERVICE_ENV["MCP_SERVICE_USER_AUTHORIZED_PARTIES"],),
        "user_jwks_uri": SERVICE_ENV["MCP_SERVICE_USER_JWKS_URI"],
    }
    values.update(overrides)
    return ServiceConfig(**values)


class _Ctx:
    def __init__(self, headers: dict[str, str] | None = None) -> None:
        self.request_context = _FakeRequestContext(_FakeRequest(headers or {}))


class _Gate:
    """The gate with the control item an operator would have written: enabled, pinned to ``namespaces``.

    ``control_refusal`` is what reading the control item answers instead (not enabled, no pin, the
    table unreachable); ``refusal`` is what the counters answer. Reads are counted apart from the
    journal, which stays the order of what a call does once it is admitted.
    """

    def __init__(self, journal: list, refusal: ServiceRefusal | None = None) -> None:
        self._journal = journal
        self.refusal = refusal
        self.control_refusal: ServiceRefusal | None = None
        self.namespaces: tuple[str, ...] = (NS,)
        self.reads = 0

    def control(self) -> ServiceControl:
        self.reads += 1
        if self.control_refusal:
            raise self.control_refusal
        return ServiceControl(namespaces=self.namespaces, calls_per_minute=120, calls_per_day=10_000)

    def admit(self, control: ServiceControl) -> None:
        self._journal.append("gate")
        if self.refusal:
            raise self.refusal


class _Verifier:
    """Stands for ``EndUserVerifier`` where a test is not about the token: every call is one verified user's.

    ``refusal`` makes it refuse instead. The real verifier is driven in ``test_end_user_identity.py`` and in
    the classes below that say so.
    """

    def __init__(self, journal: list) -> None:
        self._journal = journal
        self.refusal: ServiceRefusal | None = None

    def identify(self, meta: Any, *, sealed_only: bool = False) -> CallIdentity:
        self._journal.append("user")
        if self.refusal:
            raise self.refusal
        return a_user(meta)


def a_user(meta: Any = None, *, groups: tuple[str, ...] = ()) -> CallIdentity:
    """The identity of a call made for one verified user (no real token behind it)."""
    return CallIdentity(
        user=EndUser(
            sub=USER_SUB,
            email=USER_EMAIL,
            groups=groups,
            authorized_party="launchpad-web",
            token="user-token",  # noqa: S106 - a label, not a credential
            claims={"sub": USER_SUB, "email": USER_EMAIL},
        ),
        caller_ref=caller_ref_of((meta or {}).get(CALLER_REF_META_KEY)),
    )


class _Harness:
    """Service tools over recording fakes; ``journal`` is the order in which things happened."""

    def __init__(self, config: ServiceConfig | None = None, *, result: str = '{"ok": true}') -> None:
        self.config = config or _config()
        self.journal: list[Any] = []
        self.calls: list[tuple[str, dict]] = []
        self.gate = _Gate(self.journal)
        self.result = result
        self.stock_error: Exception | None = None
        self.verifier = _Verifier(self.journal)
        self.hold: asyncio.Event | None = None
        self.mcp = ServiceFastMCP(self.config, name="coa", stateless_http=True)
        for name in TOOL_NAMES:
            self.mcp.add_tool(self._stock(name), name=name)
        self.tools = register_service_tools(
            self.mcp,
            self.config,
            stock={name: self._stock(name) for name in TOOL_NAMES},
            gate=self.gate,  # type: ignore[arg-type]
            verifier=self.verifier,  # type: ignore[arg-type]
        )

    def _stock(self, name: str) -> Any:
        async def stock(ctx: Any, **arguments: Any) -> str:
            self.journal.append(f"stock:{name}")
            self.calls.append((name, arguments))
            if self.hold is not None:
                await self.hold.wait()
            if self.stock_error:
                raise self.stock_error
            return self.result

        return stock

    async def call(self, name: str, arguments: dict | None = None) -> Any:
        """Through FastMCP, as a client's ``tools/call`` arrives."""
        return await self.mcp.call_tool(name, arguments or {})


def _raised_from(error: Exception, cause: Exception) -> Exception:
    """``error`` as ``raise error from cause`` leaves it."""
    try:
        raise error from cause
    except type(error) as raised:
        return raised


def _audit(logs: list[dict]) -> list[dict]:
    return [entry for entry in logs if entry["event"] == "mcp_service_call"]


MINIMAL: dict[str, dict] = {
    "list_metrics": {},
    "describe_schema": {},
    "query": {"query": "total paid orders"},
    "translate_sparql": {"query": "orders"},
    "rag_retrieval": {"query": "orders"},
    "graph_traversal": {"startUri": "urn:x"},
}


class TestOrderOfChecks:
    @pytest.mark.parametrize("tool", TOOL_NAMES)
    async def test_an_unpinned_namespace_is_refused_before_anything_else(self, tool: str) -> None:
        harness = _Harness()
        with structlog.testing.capture_logs() as logs, pytest.raises(ToolError) as caught:
            await harness.call(tool, {**MINIMAL[tool], "namespaceId": OTHER_NS})
        assert "does not serve the requested namespace" in str(caught.value)
        # The control item was read - the pin is in it - and nothing after that happened:
        # the call was not counted, no token was asked for, the stock tool (which looks the
        # grant up) was not called.
        assert harness.gate.reads == 1
        assert harness.journal == []
        (line,) = _audit(logs)
        assert (line["tool"], line["outcome"], line["reason"]) == (tool, "refused", "namespace_not_pinned")
        assert line["namespace"] == OTHER_NS
        assert line["principal"] == PRINCIPAL
        assert line["log_level"] == "warning"

    @pytest.mark.parametrize("tool", TOOL_NAMES)
    async def test_every_tool_hands_what_was_asked_for_to_the_shared_steps_and_does_nothing_itself(
        self, tool: str
    ) -> None:
        """No tool reaches the gate, the verifier, the token or a stock tool on its own: only through ``_run``."""
        import ast
        import inspect
        import textwrap

        function = ast.parse(textwrap.dedent(inspect.getsource(getattr(service_tools.ServiceTools, tool)))).body[0]
        assert isinstance(function, ast.AsyncFunctionDef)
        (awaited,) = [node.value for node in ast.walk(function) if isinstance(node, ast.Await)]
        assert isinstance(awaited, ast.Call)
        assert ast.unparse(awaited.func) == "self._run"
        assert [ast.unparse(argument) for argument in awaited.args[:3]] == [repr(tool), "ctx", "namespaceId"]
        own = {
            node.attr
            for node in ast.walk(function)
            if isinstance(node, ast.Attribute) and ast.unparse(node.value) == "self"
        }
        assert own <= {"_run", "_config", "_default_applied"}

    def test_the_shared_steps_begin_with_the_control_item_and_then_the_pin(self) -> None:
        """Before any argument is looked at: ``options()`` is the third statement, not the first."""
        import ast
        import inspect
        import textwrap

        function = ast.parse(textwrap.dedent(inspect.getsource(service_tools.ServiceTools._run))).body[0]
        assert isinstance(function, ast.AsyncFunctionDef)
        (attempt,) = [node for node in function.body if isinstance(node, ast.Try)]
        assert [ast.unparse(statement) for statement in attempt.body[:3]] == [
            "control = await asyncio.to_thread(self._gate.control)",
            "namespace = pinned_namespace(control, requested) if self._may_view is None "
            "else namespace_to_choose(control, requested)",
            "arguments = options()",
        ]
        # Nothing before the try touches the gate, the verifier or a stock tool either.
        before = "\n".join(ast.unparse(node) for node in function.body[: function.body.index(attempt)])
        assert not any(name in before.split("def audit")[0] for name in ("_gate", "_verifier", "_stock", "_warm_token"))

    @pytest.mark.parametrize(
        ("tool", "refused_option"),
        [
            ("list_metrics", {"maxResults": 10**9}),
            ("describe_schema", {"maxResults": 10**9}),
            ("query", {"mode": "deep-reasoning"}),
            ("rag_retrieval", {"topK": 10**9}),
            ("graph_traversal", {"maxResults": 10**9}),
        ],
    )
    async def test_an_unpinned_namespace_is_refused_before_any_argument_is_looked_at(
        self, tool: str, refused_option: dict
    ) -> None:
        harness = _Harness()
        with pytest.raises(ToolError, match="not available|may not exceed|must be"):
            await harness.call(tool, {**MINIMAL[tool], **refused_option})
        with structlog.testing.capture_logs() as logs, pytest.raises(ToolError) as caught:
            await harness.call(tool, {**MINIMAL[tool], **refused_option, "namespaceId": OTHER_NS})
        assert "does not serve the requested namespace" in str(caught.value)
        assert harness.journal == []
        assert _audit(logs)[0]["reason"] == "namespace_not_pinned"

    @pytest.mark.parametrize("tool", TOOL_NAMES)
    @pytest.mark.parametrize("requested", [None, NS, OTHER_NS])
    async def test_an_endpoint_without_a_pin_refuses_every_call_whatever_it_asks_for(
        self, tool: str, requested: str | None
    ) -> None:
        """Nobody has said which namespace this endpoint serves: it serves none, not all and not a default."""
        harness = _Harness()
        harness.gate.control_refusal = ServiceRefusal("no_namespace_pin", service_mode.NO_NAMESPACE_MESSAGE)
        arguments = dict(MINIMAL[tool]) if requested is None else {**MINIMAL[tool], "namespaceId": requested}
        with structlog.testing.capture_logs() as logs, pytest.raises(ToolError) as caught:
            await harness.call(tool, arguments)
        assert str(caught.value).endswith(NO_NAMESPACE_MESSAGE)
        assert "no data domain is open to agents yet" in str(caught.value)
        assert harness.journal == []
        assert harness.calls == []
        (line,) = _audit(logs)
        assert (line["tool"], line["outcome"], line["reason"]) == (tool, "refused", "no_namespace_pin")
        # What the caller asked for, as it asked: nothing has said yet which namespace the call is for.
        assert line["namespace"] == requested
        assert line["identity"] is None

    @pytest.mark.parametrize("reason", ["disabled", "policy_unverified", "bad_namespace_pin", "limiter_unavailable"])
    async def test_what_the_control_item_refuses_is_refused_before_the_pin_and_counted_nowhere(
        self, reason: str
    ) -> None:
        harness = _Harness()
        harness.gate.control_refusal = ServiceRefusal(reason, f"refused: {reason}")
        with structlog.testing.capture_logs() as logs, pytest.raises(ToolError, match=f"refused: {reason}"):
            await harness.call("query", {"query": "q", "namespaceId": OTHER_NS, "mode": "deep-reasoning"})
        assert harness.journal == []
        (line,) = _audit(logs)
        assert (line["outcome"], line["reason"], line["namespace"]) == ("refused", reason, OTHER_NS)

    async def test_the_pin_an_operator_changes_is_in_force_at_the_next_call(self) -> None:
        """The control item is read at every call; the tools keep nothing of it."""
        harness = _Harness()
        await harness.call("list_metrics", {"namespaceId": NS})
        harness.gate.namespaces = (OTHER_NS,)
        with pytest.raises(ToolError, match="does not serve the requested namespace"):
            await harness.call("list_metrics", {"namespaceId": NS})
        await harness.call("list_metrics", {"namespaceId": OTHER_NS})
        await harness.call("list_metrics")  # the only one pinned
        assert [call[1]["namespaceId"] for call in harness.calls] == [NS, OTHER_NS, OTHER_NS]
        assert harness.gate.reads == 4

    async def test_a_call_under_way_when_the_pin_changes_runs_to_its_end_in_the_namespace_it_was_admitted_for(
        self,
    ) -> None:
        harness = _Harness()
        harness.hold = asyncio.Event()
        running = asyncio.create_task(harness.call("list_metrics", {"namespaceId": NS}))
        while not harness.calls:
            await asyncio.sleep(0.01)
        harness.gate.namespaces = (OTHER_NS,)
        with pytest.raises(ToolError, match="does not serve the requested namespace"):
            await harness.call("list_metrics", {"namespaceId": NS})
        harness.hold.set()
        await running
        assert [call[1]["namespaceId"] for call in harness.calls] == [NS]

    @pytest.mark.parametrize("tool", TOOL_NAMES)
    async def test_a_permitted_call_goes_gate_then_user_then_stock(self, tool: str) -> None:
        harness = _Harness()
        with structlog.testing.capture_logs() as logs:
            await harness.call(tool, MINIMAL[tool])
        assert harness.journal == ["gate", "user", f"stock:{tool}"]
        assert harness.calls[0][1]["namespaceId"] == NS
        (line,) = _audit(logs)
        assert (line["tool"], line["outcome"], line["reason"]) == (tool, "ok", None)
        assert line["namespace"] == NS
        assert line["result_chars"] == len('{"ok": true}')
        assert isinstance(line["duration_ms"], int)
        assert line["log_level"] == "info"

    async def test_a_refused_option_is_refused_before_the_gate(self) -> None:
        harness = _Harness()
        with structlog.testing.capture_logs() as logs, pytest.raises(ToolError, match="mode is not available"):
            await harness.call("query", {"query": "q", "mode": "deep-reasoning"})
        assert harness.journal == []
        (line,) = _audit(logs)
        assert (line["outcome"], line["reason"], line["namespace"]) == ("refused", "option_not_allowed", NS)

    @pytest.mark.parametrize(
        "reason", ["disabled", "policy_unverified", "rate_minute", "rate_day", "limiter_unavailable"]
    )
    async def test_a_gate_refusal_stops_the_call_before_the_user_and_the_stock_tool(self, reason: str) -> None:
        harness = _Harness()
        harness.gate.refusal = ServiceRefusal(reason, f"refused: {reason}")
        with structlog.testing.capture_logs() as logs, pytest.raises(ToolError, match=f"refused: {reason}"):
            await harness.call("list_metrics")
        assert harness.journal == ["gate"]
        (line,) = _audit(logs)
        assert (line["outcome"], line["reason"]) == ("refused", reason)

    @pytest.mark.parametrize("tool", TOOL_NAMES)
    async def test_a_call_that_names_no_user_stops_before_the_stock_tool(self, tool: str) -> None:
        """The REAL verifier, a request without ``coa/user-token``: such
        a call never goes on as the service principal."""
        harness = _Harness()
        harness.tools._verifier = EndUserVerifier(harness.config)
        with structlog.testing.capture_logs() as logs, pytest.raises(ToolError) as caught:
            await harness.call(tool, MINIMAL[tool])
        assert harness.journal == ["gate"]
        assert harness.calls == []
        assert f"Error executing tool {tool}: coa.identity.no_user: " in str(caught.value)
        (line,) = _audit(logs)
        assert (line["outcome"], line["reason"]) == ("refused", "user_token_missing")
        assert (line["identity"], line["end_user"], line["no_user_reason"]) == (None, None, "not_stated")

    async def test_a_refusal_of_the_verifier_stops_the_call_before_the_stock_tool(self) -> None:
        harness = _Harness()
        harness.verifier.refusal = ServiceRefusal("user_inactive", "coa.identity.user_inactive: no longer valid")
        with structlog.testing.capture_logs() as logs, pytest.raises(ToolError, match="no longer valid"):
            await harness.call("list_metrics")
        assert harness.journal == ["gate", "user"]
        assert _audit(logs)[0]["reason"] == "user_inactive"

    async def test_a_refusal_from_the_stock_tool_is_audited_as_a_refusal(self) -> None:
        harness = _Harness()
        harness.stock_error = ServiceRefusal("user_token_missing", "coa.identity.no_user: no data was read")
        with structlog.testing.capture_logs() as logs, pytest.raises(ToolError, match="no data was read"):
            await harness.call("list_metrics")
        assert (_audit(logs)[0]["outcome"], _audit(logs)[0]["reason"]) == ("refused", "user_token_missing")

    async def test_a_failure_of_the_stock_tool_is_passed_on_and_audited_by_kind_only(self) -> None:
        harness = _Harness()
        harness.stock_error = ValueError("Cedar policy denied action 'query' for user 'x' on namespace 'y'")
        with structlog.testing.capture_logs() as logs, pytest.raises(ToolError, match="Cedar policy denied"):
            await harness.call("query", {"query": "q"})
        (line,) = _audit(logs)
        assert (line["outcome"], line["reason"]) == ("error", "ValueError")
        assert "Cedar" not in json.dumps(line)

    @pytest.mark.parametrize("reason", ["no_grant", "action_denied"])
    async def test_a_denial_by_the_grant_resolver_is_audited_as_a_refusal(self, reason: str) -> None:
        """The stock tools pass a resolver error on as ``ValueError(...) from error``; the kind is read
        from that cause, never from the text. A line that said ``error`` / ``ValueError`` would not be
        counted by the refusals metric."""
        message = f"User '{PRINCIPAL}' has no grants on namespace '{NS}' and is not an admin"
        harness = _Harness()
        harness.stock_error = _raised_from(ValueError(message), GrantDeniedError(reason, message))
        with structlog.testing.capture_logs() as logs, pytest.raises(ToolError) as caught:
            await harness.call("list_metrics")
        # The caller reads a code and a sentence. The resolver's own text names the principal's subject
        # and the namespace id: a tool error goes to the calling agent's model and its user, so it is not
        # passed on (who and where are on the audit line and in the resolver's log).
        assert str(caught.value) == f"Error executing tool list_metrics: {NOT_AUTHORIZED_TEXT}"
        assert PRINCIPAL not in str(caught.value) and NS not in str(caught.value)
        (line,) = _audit(logs)
        assert (line["outcome"], line["reason"]) == ("refused", reason)
        assert (line["principal"], line["namespace"]) == (PRINCIPAL, NS)
        assert line["log_level"] == "warning"
        assert "no grants" not in json.dumps(line)

    @pytest.mark.parametrize("tool", ["query", "translate_sparql", "rag_retrieval", "graph_traversal"])
    async def test_a_refusal_by_the_context_manager_is_audited_as_a_refusal(self, tool: str) -> None:
        """Serve answered 403 in its response. The stock tools pass that on as
        ``ValueError("CM 403: ...") from error``; the kind is read from the type of that cause. A line
        that said ``error`` / ``ValueError`` would not be counted by the refusals metric."""
        harness = _Harness()
        harness.stock_error = _raised_from(
            ValueError("CM 403: Access denied"), ContextManagerDeniedError(403, "Access denied")
        )
        with structlog.testing.capture_logs() as logs, pytest.raises(ToolError) as caught:
            await harness.call(tool, MINIMAL[tool])
        assert str(caught.value) == f"Error executing tool {tool}: CM 403: Access denied"
        (line,) = _audit(logs)
        assert (line["outcome"], line["reason"]) == ("refused", "cm_denied")
        assert line["log_level"] == "warning"
        assert "Access denied" not in json.dumps(line)

    @pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 422, 429, 500, 502, 503, 504])
    async def test_any_other_context_manager_failure_stays_an_error(self, status: int) -> None:
        """Only the denied type is a refusal. A plain ``ContextManagerError`` - any status, 403 included (that
        one is AgentCore refusing this runtime's invocation, at the HTTP level) - is an error, whatever its
        text says."""
        harness = _Harness()
        harness.stock_error = _raised_from(
            ValueError(f"CM {status}: Access denied"), ContextManagerError(status, "Access denied")
        )
        with structlog.testing.capture_logs() as logs, pytest.raises(ToolError, match=f"CM {status}"):
            await harness.call("query", {"query": "q"})
        (line,) = _audit(logs)
        assert (line["outcome"], line["reason"]) == ("error", "ValueError")

    async def test_a_message_that_only_looks_like_a_refusal_is_an_error(self) -> None:
        harness = _Harness()
        harness.stock_error = ValueError("CM 403: Access denied")
        with structlog.testing.capture_logs() as logs, pytest.raises(ToolError, match="CM 403"):
            await harness.call("query", {"query": "q"})
        (line,) = _audit(logs)
        assert (line["outcome"], line["reason"]) == ("error", "ValueError")

    async def test_a_page_token_the_metric_service_rejects_is_a_refusal(self) -> None:
        """``list_metrics`` with a ``nextToken`` the metric service did not mint: its list handler answers 400,
        which it does only for a request parameter it will not accept. The stock tool lets the client's error
        through as it is, and the line says ``refused`` / ``invalid_argument``."""
        harness = _Harness()
        harness.stock_error = LambdaApiError(400, json.dumps({"message": "Invalid nextToken"}))
        with structlog.testing.capture_logs() as logs, pytest.raises(ToolError) as caught:
            await harness.call("list_metrics", {"nextToken": "made-up"})
        assert 'Lambda returned 400: {"message": "Invalid nextToken"}' in str(caught.value)
        (line,) = _audit(logs)
        assert (line["outcome"], line["reason"]) == ("refused", "invalid_argument")
        assert "nextToken" not in json.dumps(line)

    @pytest.mark.parametrize(
        ("tool", "error"),
        [
            ("list_metrics", LambdaApiError(403, "{}")),
            ("list_metrics", LambdaApiError(404, "{}")),
            ("list_metrics", LambdaApiError(429, "{}")),
            ("list_metrics", LambdaApiError(500, "{}")),
            ("list_metrics", LambdaInvokeError("Lambda invoke failed")),
            # describe_schema's backend passes on whatever the ontology engine answered: not decided here.
            ("describe_schema", LambdaApiError(400, "{}")),
            ("describe_schema", LambdaApiError(422, "{}")),
        ],
    )
    async def test_any_other_backend_failure_of_the_two_listing_tools_stays_an_error(
        self, tool: str, error: Exception
    ) -> None:
        harness = _Harness()
        harness.stock_error = error
        with structlog.testing.capture_logs() as logs, pytest.raises(ToolError):
            await harness.call(tool, MINIMAL[tool])
        (line,) = _audit(logs)
        assert (line["outcome"], line["reason"]) == ("error", type(error).__name__)

    async def test_a_400_as_the_cause_of_another_error_is_not_read_as_a_refusal(self) -> None:
        harness = _Harness()
        harness.stock_error = _raised_from(ValueError("wrapped"), LambdaApiError(400, "{}"))
        with structlog.testing.capture_logs() as logs, pytest.raises(ToolError):
            await harness.call("list_metrics")
        (line,) = _audit(logs)
        assert (line["outcome"], line["reason"]) == ("error", "ValueError")

    async def test_a_resolver_failure_that_is_not_a_denial_stays_an_error(self) -> None:
        harness = _Harness()
        harness.stock_error = _raised_from(
            ValueError("Failed to resolve grant for user 'x': boom"), GrantResolutionError("Failed to resolve grant")
        )
        with structlog.testing.capture_logs() as logs, pytest.raises(ToolError) as caught:
            await harness.call("list_metrics")
        # Not a refusal and not a code: the grant could not be read. Neither the subject nor what the
        # lower layer said ("boom") is passed on.
        assert str(caught.value) == (
            "Error executing tool list_metrics: The grant for this call could not be read; try again later"
        )
        (line,) = _audit(logs)
        assert (line["outcome"], line["reason"]) == ("error", "ValueError")

    async def test_any_other_failure_of_the_stock_tool_keeps_its_own_text(self) -> None:
        harness = _Harness()
        harness.stock_error = _raised_from(ValueError("CM 502: upstream"), ContextManagerError(502, "upstream"))
        with pytest.raises(ToolError, match="CM 502: upstream"):
            await harness.call("query", {"query": "q"})


class TestConcurrencyAndTime:
    async def test_one_call_over_the_bound_is_refused_and_not_counted(self) -> None:
        harness = _Harness(_config(max_concurrent=2))
        harness.hold = asyncio.Event()
        running = [asyncio.create_task(harness.call("list_metrics")) for _ in range(2)]
        for _ in range(200):
            if len(harness.calls) == 2:
                break
            await asyncio.sleep(0.005)
        assert len(harness.calls) == 2
        with structlog.testing.capture_logs() as logs, pytest.raises(ToolError, match="busy"):
            await harness.call("list_metrics")
        assert _audit(logs)[0]["reason"] == "busy"
        assert harness.journal.count("gate") == 2
        harness.hold.set()
        await asyncio.gather(*running)
        harness.hold = None
        await harness.call("list_metrics")
        assert harness.journal.count("gate") == 3

    async def test_a_call_that_outlasts_its_budget_is_stopped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(service_tools, "_SERVE_WAIT_GRACE_S", 0.02)
        harness = _Harness(_config(max_timeout_ms=30))
        harness.hold = asyncio.Event()
        with structlog.testing.capture_logs() as logs, pytest.raises(ToolError) as stopped:
            # The outer limit is the test's own: without the bound under test the call would never return.
            await asyncio.wait_for(harness.call("translate_sparql", {"query": "q"}), timeout=5)
        # What the calling agent's model is told: not "no data", and to call again, once.
        assert str(stopped.value).endswith(f"The call took too long and was stopped. {TIMEOUT_HINT}")
        (line,) = _audit(logs)
        assert (line["outcome"], line["reason"]) == ("error", "timeout")
        # The place is free again.
        harness.hold = None
        await harness.call("translate_sparql", {"query": "q"})

    def test_the_default_budget_stays_under_the_shortest_wait_in_the_calling_chain(self) -> None:
        """What a caller waits for at most is the budget, the grace, and what the gateway adds outside the
        container (2.8 s measured). The shortest wait on the way here is the console's own "try a tool"
        call: 60 s. An agent's gateway client waits 300 s for a read; AWS gives a gateway invocation 15 min."""
        longest = service_mode.DEFAULT_MAX_TIMEOUT_MS / 1000 + service_tools._SERVE_WAIT_GRACE_S + 3.0
        assert longest <= 60 - 5
        console = Path(__file__).resolve().parents[5] / "launchpad/backend/app/services/mcp_client.py"
        if console.is_file():  # the console's sources are next to this tree: the 60 is still its number
            assert re.search(r"def _rpc\([^)]*timeout: float = 60\b", console.read_text())

    async def test_the_wait_follows_the_budget_given_to_serve(self, monkeypatch: pytest.MonkeyPatch) -> None:
        waits: list[float] = []
        real_wait_for = asyncio.wait_for

        async def wait_for(awaitable: Any, timeout: float) -> Any:
            waits.append(timeout)
            return await real_wait_for(awaitable, timeout)

        monkeypatch.setattr(service_tools.asyncio, "wait_for", wait_for)
        harness = _Harness()
        await harness.call("query", {"query": "q", "timeoutMs": 5000})
        await harness.call("query", {"query": "q"})
        await harness.call("rag_retrieval", {"query": "q"})
        assert waits == [7.0, 47.0, 47.0]


class TestWhatReachesTheStockTools:
    async def test_query_defaults(self) -> None:
        harness = _Harness()
        await harness.call("query", {"query": "total paid orders"})
        assert harness.calls == [
            (
                "query",
                {
                    "namespaceId": NS,
                    "query": "total paid orders",
                    "execute": None,
                    "tierOverride": None,
                    "mode": None,
                    "strategy": None,
                    "dimensions": None,
                    "includeSupporting": True,
                    "includeDebugInfo": False,
                    "maxResults": 200,
                    "timeoutMs": 45_000,
                },
            )
        ]

    async def test_query_allowed_values_pass_through(self) -> None:
        harness = _Harness()
        dimensions = [{"name": "region", "value": "north"}]
        await harness.call(
            "query",
            {
                "query": "q",
                "namespaceId": NS,
                "execute": False,
                "mode": "standard",
                "strategy": "nl_to_sql",
                "dimensions": dimensions,
                "includeSupporting": False,
                "includeDebugInfo": False,
                "maxResults": 20,
                "timeoutMs": 9000,
            },
        )
        assert harness.calls[0][1] == {
            "namespaceId": NS,
            "query": "q",
            "execute": False,
            "tierOverride": None,
            "mode": "standard",
            "strategy": "nl_to_sql",
            "dimensions": dimensions,
            "includeSupporting": False,
            "includeDebugInfo": False,
            "maxResults": 20,
            "timeoutMs": 9000,
        }

    @pytest.mark.parametrize(
        ("tool", "arguments", "named"),
        [
            ("query", {"query": "q", "mode": "deep-reasoning"}, "mode"),
            ("query", {"query": "q", "strategy": "best"}, "strategy"),
            ("query", {"query": "q", "tierOverride": 3}, "tierOverride"),
            ("query", {"query": "q", "includeDebugInfo": True}, "includeDebugInfo"),
            ("query", {"query": "q", "maxResults": 201}, "maxResults"),
            ("query", {"query": "q", "timeoutMs": 45_001}, "timeoutMs"),
            ("list_metrics", {"maxResults": 201}, "maxResults"),
            ("describe_schema", {"maxResults": 500}, "maxResults"),
            ("graph_traversal", {"startUri": "urn:x", "maxResults": 1000}, "maxResults"),
            ("rag_retrieval", {"query": "q", "topK": 201}, "topK"),
            ("rag_retrieval", {"query": "q", "topK": 0}, "topK"),
        ],
    )
    async def test_refused_options_never_reach_the_stock_tool(self, tool: str, arguments: dict, named: str) -> None:
        harness = _Harness()
        with pytest.raises(ToolError, match=f"{named} "):
            await harness.call(tool, arguments)
        assert harness.calls == []

    async def test_the_other_tools(self) -> None:
        harness = _Harness()
        await harness.call("list_metrics", {"nextToken": "n1"})
        await harness.call("list_metrics", {"maxResults": 5})
        await harness.call("describe_schema", {"includeProperties": False, "classFilter": "urn:c#"})
        await harness.call("translate_sparql", {"query": "orders"})
        await harness.call("rag_retrieval", {"query": "orders"})
        await harness.call("rag_retrieval", {"query": "orders", "topK": 50, "minScore": 0.4})
        await harness.call(
            "graph_traversal",
            {"startUri": "urn:x", "maxDepth": 3, "direction": "outgoing", "relationshipFilter": ["urn:p"]},
        )
        assert [arguments for _, arguments in harness.calls] == [
            {"namespaceId": NS, "maxResults": 200, "nextToken": "n1"},
            {"namespaceId": NS, "maxResults": 5, "nextToken": None},
            {"namespaceId": NS, "maxResults": 25, "includeProperties": False, "classFilter": "urn:c#"},
            {"namespaceId": NS, "query": "orders"},
            {
                "namespaceId": NS,
                "query": "orders",
                "topK": 10,
                "minScore": None,
                "sourceFilter": None,
                "entityFilter": None,
            },
            {
                "namespaceId": NS,
                "query": "orders",
                "topK": 50,
                "minScore": 0.4,
                "sourceFilter": None,
                "entityFilter": None,
            },
            {
                "namespaceId": NS,
                "startUri": "urn:x",
                "maxDepth": 3,
                "direction": "outgoing",
                "maxResults": 25,
                "relationshipFilter": ["urn:p"],
            },
        ]

    @pytest.mark.parametrize("tool", ["describe_schema", "graph_traversal"])
    async def test_no_max_results_means_the_configured_default_and_the_line_says_so(self, tool: str) -> None:
        harness = _Harness(_config(default_max_results=30))
        with structlog.testing.capture_logs() as logs:
            await harness.call(tool, MINIMAL[tool])
            await harness.call(tool, {**MINIMAL[tool], "maxResults": None})
            await harness.call(tool, {**MINIMAL[tool], "maxResults": 200})
            await harness.call(tool, {**MINIMAL[tool], "maxResults": 7})
        assert [arguments["maxResults"] for _, arguments in harness.calls] == [30, 30, 200, 7]
        assert [line["default_max_results"] for line in _audit(logs)] == [30, 30, None, None]
        with pytest.raises(ToolError, match="maxResults may not exceed 200"):
            await harness.call(tool, {**MINIMAL[tool], "maxResults": 201})

    async def test_the_default_result_size_is_25_and_never_above_the_cap(self) -> None:
        harness = _Harness()
        await harness.call("describe_schema")
        assert harness.calls[0][1]["maxResults"] == 25
        small = _Harness(_config(max_results=4))
        await small.call("graph_traversal", {"startUri": "urn:x"})
        assert small.calls[0][1]["maxResults"] == 4

    async def test_the_default_result_size_is_for_those_two_tools_only(self) -> None:
        harness = _Harness(_config(default_max_results=30))
        with structlog.testing.capture_logs() as logs:
            await harness.call("list_metrics")
            await harness.call("query", {"query": "q"})
            await harness.call("rag_retrieval", {"query": "q"})
            await harness.call("translate_sparql", {"query": "q"})
        assert [arguments.get("maxResults") for _, arguments in harness.calls] == [200, 200, None, None]
        assert harness.calls[2][1]["topK"] == 10
        assert [line["default_max_results"] for line in _audit(logs)] == [None, None, None, None]

    async def test_include_properties_is_as_it_always_was_when_nothing_is_configured(self) -> None:
        """No ``defaultIncludeProperties``: properties are included unless the caller says otherwise, and what
        the caller says is passed on. The line says when the endpoint chose."""
        harness = _Harness()
        with structlog.testing.capture_logs() as logs:
            await harness.call("describe_schema")
            await harness.call("describe_schema", {"includeProperties": None})
            await harness.call("describe_schema", {"includeProperties": True})
            await harness.call("describe_schema", {"includeProperties": False})
        assert [arguments["includeProperties"] for _, arguments in harness.calls] == [True, True, True, False]
        assert [line["default_include_properties"] for line in _audit(logs)] == [True, True, None, None]

    async def test_include_properties_takes_the_configured_default_and_the_line_says_so(self) -> None:
        harness = _Harness(_config(default_include_properties=False))
        with structlog.testing.capture_logs() as logs:
            await harness.call("describe_schema")
            await harness.call("describe_schema", {"includeProperties": None})
            await harness.call("describe_schema", {"includeProperties": True})
            await harness.call("describe_schema", {"includeProperties": False})
            await harness.call("describe_schema", {"maxResults": 5})
        assert [arguments["includeProperties"] for _, arguments in harness.calls] == [False, False, True, False, False]
        assert [line["default_include_properties"] for line in _audit(logs)] == [False, False, None, None, False]
        # Independent of the default result size, which is on the line by its own rule.
        assert [line["default_max_results"] for line in _audit(logs)] == [25, 25, 25, 25, None]

    async def test_the_include_properties_default_is_for_describe_schema_only(self) -> None:
        harness = _Harness(_config(default_include_properties=False))
        with structlog.testing.capture_logs() as logs:
            for tool in TOOL_NAMES:
                if tool != "describe_schema":
                    await harness.call(tool, MINIMAL[tool])
        assert [line["default_include_properties"] for line in _audit(logs)] == [None] * 5
        assert not any("includeProperties" in arguments for _, arguments in harness.calls)

    async def test_the_include_properties_default_is_on_the_line_of_a_call_refused_later(self) -> None:
        harness = _Harness(_config(default_include_properties=False))
        harness.gate.refusal = ServiceRefusal("rate_minute", "Rate limit reached; retry in a minute")
        with structlog.testing.capture_logs() as logs, pytest.raises(ToolError):
            await harness.call("describe_schema")
        (line,) = _audit(logs)
        assert (line["outcome"], line["default_include_properties"]) == ("refused", False)

    async def test_the_default_is_on_the_line_of_a_call_that_was_refused_later(self) -> None:
        harness = _Harness()
        harness.gate.refusal = ServiceRefusal("rate_minute", "Rate limit reached; retry in a minute")
        with structlog.testing.capture_logs() as logs, pytest.raises(ToolError):
            await harness.call("describe_schema")
        (line,) = _audit(logs)
        assert (line["outcome"], line["default_max_results"]) == ("refused", 25)

    @pytest.mark.parametrize(
        ("tool", "argument", "sent", "received"),
        [
            ("list_metrics", "maxResults", "10", 10),
            ("describe_schema", "maxResults", "10", 10),
            ("query", "maxResults", "10", 10),
            ("query", "timeoutMs", "9000", 9000),
            ("rag_retrieval", "topK", "10", 10),
            ("rag_retrieval", "minScore", "0.5", 0.5),
            ("graph_traversal", "maxResults", "10", 10),
            ("graph_traversal", "maxDepth", "3", 3),
        ],
    )
    async def test_a_number_sent_as_a_string_is_still_read_as_the_number(
        self, tool: str, argument: str, sent: str, received: float
    ) -> None:
        """The server accepts more than the published schema says: FastMCP reads "10" as 10, and
        ``null`` as absent. (A gateway that validates against the schema refuses the string before it gets here.)"""
        harness = _Harness()
        await harness.call(tool, {**MINIMAL[tool], argument: sent})
        assert harness.calls[0][1][argument] == received
        if argument != "maxDepth":  # the one numeric argument with a default of its own; null is not accepted
            absent = _Harness()
            await absent.call(tool, MINIMAL[tool])
            await harness.call(tool, {**MINIMAL[tool], argument: None})
            assert harness.calls[1] == absent.calls[0]

    @pytest.mark.parametrize(
        ("tool", "argument", "sent"),
        [
            ("list_metrics", "maxResults", "ten"),
            ("describe_schema", "maxResults", 1.5),
            ("query", "timeoutMs", "soon"),
            ("rag_retrieval", "topK", [10]),
            ("rag_retrieval", "minScore", "high"),
            ("graph_traversal", "maxResults", {"n": 1}),
        ],
    )
    async def test_what_is_not_a_number_is_refused_by_fastmcp(self, tool: str, argument: str, sent: Any) -> None:
        harness = _Harness()
        with pytest.raises(ToolError, match=argument):
            await harness.call(tool, {**MINIMAL[tool], argument: sent})
        assert harness.calls == []

    async def test_the_default_top_k_respects_a_smaller_cap(self) -> None:
        harness = _Harness(_config(max_results=4))
        await harness.call("rag_retrieval", {"query": "q"})
        assert harness.calls[0][1]["topK"] == 4

    async def test_with_two_namespaces_pinned_each_is_served_and_absent_is_refused(self) -> None:
        harness = _Harness()
        harness.gate.namespaces = (NS, OTHER_NS)
        await harness.call("list_metrics", {"namespaceId": OTHER_NS})
        assert harness.calls[0][1]["namespaceId"] == OTHER_NS
        with pytest.raises(ToolError, match="namespaceId is required"):
            await harness.call("list_metrics")


class TestUndeclaredArguments:
    @pytest.mark.parametrize("tool", TOOL_NAMES)
    async def test_an_undeclared_argument_is_refused_and_named(self, tool: str) -> None:
        harness = _Harness()
        with structlog.testing.capture_logs() as logs, pytest.raises(ToolError) as caught:
            await harness.call(tool, {**MINIMAL[tool], "userId": "someone@example.com"})
        assert str(caught.value) == f"Unknown argument for {tool}: userId"
        assert harness.journal == []
        (line,) = _audit(logs)
        assert (line["tool"], line["outcome"], line["reason"]) == (tool, "refused", "undeclared_argument")

    async def test_arguments_of_another_tool_are_undeclared_here(self) -> None:
        harness = _Harness()
        with pytest.raises(ToolError, match="Unknown argument for translate_sparql: tierOverride"):
            await harness.call("translate_sparql", {"query": "q", "tierOverride": 3})
        with pytest.raises(ToolError, match="Unknown argument for list_metrics: status"):
            await harness.call("list_metrics", {"status": "ACTIVE"})

    async def test_a_long_argument_name_is_cut_in_the_message(self) -> None:
        harness = _Harness()
        with pytest.raises(ToolError) as caught:
            await harness.call("list_metrics", {"x" * 5000: 1})
        assert len(str(caught.value)) < 200

    async def test_stock_fastmcp_ignores_the_same_argument(self) -> None:
        """Why the check exists: without it the extra argument is dropped silently."""
        seen: list[dict] = []

        async def tool(namespaceId: str) -> str:
            seen.append({"namespaceId": namespaceId})
            return "ok"

        plain = FastMCP(name="plain")
        plain.add_tool(tool, name="tool")
        await plain.call_tool("tool", {"namespaceId": NS, "userId": "x"})
        assert seen == [{"namespaceId": NS}]

    async def test_an_unknown_tool_is_fastmcps_own_error(self) -> None:
        harness = _Harness()
        with pytest.raises(ToolError, match="Unknown tool"):
            await harness.call("delete_everything", {"a": 1})


class TestAuditLine:
    async def test_carries_the_ids_of_the_call(self) -> None:
        harness = _Harness()
        ctx = _Ctx(
            {
                "mcp-session-id": "mcp-session-1",
                RUNTIME_SESSION_HEADER.lower(): "runtime-session-1",
                "x-amzn-requestid": "request-1",
                "authorization": "Bearer should-never-be-logged",
            }
        )
        with structlog.testing.capture_logs() as logs:
            await harness.tools.list_metrics(ctx)  # type: ignore[arg-type]
        (line,) = _audit(logs)
        assert line["mcp_session_id"] == "mcp-session-1"
        assert line["runtime_session_id"] == "runtime-session-1"
        assert line["request_id"] == "request-1"
        assert "should-never-be-logged" not in json.dumps(line)

    async def test_absent_ids_are_null_and_long_values_are_cut(self) -> None:
        harness = _Harness()
        with structlog.testing.capture_logs() as logs:
            await harness.tools.list_metrics(_Ctx({"mcp-session-id": "s" * 4000}))  # type: ignore[arg-type]
            with pytest.raises(ValueError, match="does not serve"):
                await harness.tools.list_metrics(_Ctx(), namespaceId="n" * 4000)  # type: ignore[arg-type]
        first, second = _audit(logs)
        assert first["mcp_session_id"] == "s" * 128
        assert (first["runtime_session_id"], first["request_id"]) == (None, None)
        assert second["namespace"] == "n" * 128
        # A refusal by the pin has a duration since the pin is read from the control item.
        assert isinstance(second["duration_ms"], int)

    async def test_a_context_without_a_request_is_tolerated(self) -> None:
        class NoRequest:
            @property
            def request_context(self) -> Any:
                raise ValueError("Context is not available outside of a request")

        harness = _Harness()
        with structlog.testing.capture_logs() as logs:
            await harness.tools.list_metrics(NoRequest())  # type: ignore[arg-type]
        assert _audit(logs)[0]["mcp_session_id"] is None

    @staticmethod
    def _serve_answers(harness: _Harness, monkeypatch: pytest.MonkeyPatch, answers: list[list[dict]]) -> list[dict]:
        """Make ``query`` call serve through the real client; serve's responses carry ``answers``' events in turn."""
        sent: list[dict] = []

        @asynccontextmanager
        async def connect(*_args: Any, **kwargs: Any):
            events = answers[len(sent)]
            sent.append(kwargs["json"])
            source = MagicMock()
            source.response.status_code = 200

            async def aiter_sse():
                for data in events:
                    yield MagicMock(json=MagicMock(return_value=data))

            source.aiter_sse = aiter_sse
            yield source

        monkeypatch.setattr(context_manager, "aconnect_sse", connect)
        monkeypatch.setattr(context_manager, "_REPLAY_PAUSE_S", 0.0)
        monkeypatch.setattr(context_manager, "_REPLAY_BETWEEN_S", 0.0)
        monkeypatch.setattr(context_manager, "_REPLAY_MAX_ATTEMPTS", 2)
        client = ContextManagerClient(
            runtime_arn="arn:aws:bedrock-agentcore:us-east-1:123:runtime/cm", region="us-east-1"
        )

        async def query(ctx: Any, **arguments: Any) -> str:
            try:
                answer = await client.invoke({"query": arguments["query"], "options": {"timeoutMs": 30000}}, "token")
            except ContextManagerError as error:
                # As the stock tool passes it on.
                raise ValueError(f"CM {error.status_code}: {error.message}") from error
            return json.dumps(answer)

        harness.tools._stock = {**harness.tools._stock, "query": query}
        return sent

    async def test_a_call_sent_to_serve_a_second_time_says_so_on_its_one_line(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        harness = _Harness()
        sent = self._serve_answers(harness, monkeypatch, [[], [{"result": {"rows": 1}}], [{"result": {"rows": 1}}]])
        with structlog.testing.capture_logs() as logs:
            await harness.call("query", {"query": "total paid orders"})
            await harness.call("query", {"query": "total paid orders"})
        first, second = _audit(logs)
        # One line per tool call and one admission, whatever happened towards serve.
        assert (first["outcome"], first["cm_stream_retries"]) == ("ok", 1)
        assert harness.journal.count("gate") == 2
        assert len(sent) == 3
        # The count is the call's own: the next call starts without it.
        assert (second["outcome"], second["cm_stream_retries"]) == ("ok", None)

    async def test_a_call_that_is_never_answered_is_an_error_whose_line_counts_the_attempts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        harness = _Harness()
        sent = self._serve_answers(harness, monkeypatch, [[], [], []])
        with (
            structlog.testing.capture_logs() as logs,
            pytest.raises(ToolError, match="CM 503: Context Manager was restarting .*" + re.escape(RETRY_HINT)),
        ):
            await harness.call("query", {"query": "total paid orders"})
        (line,) = _audit(logs)
        assert (line["outcome"], line["reason"], line["cm_stream_retries"]) == ("error", "ValueError", 2)
        assert len(sent) == 3
        assert harness.journal.count("gate") == 1

    async def test_a_tool_that_never_calls_serve_has_no_retry_count(self) -> None:
        harness = _Harness()
        with structlog.testing.capture_logs() as logs:
            await harness.call("list_metrics")
            with pytest.raises(ToolError):
                await harness.call("list_metrics", {"namespaceId": "another"})
        assert [line["cm_stream_retries"] for line in _audit(logs)] == [None, None]


# Every numeric argument of the six service tools, and all there is to its published schema but the title.
NUMERIC_OPTIONS: dict[str, dict[str, dict]] = {
    "list_metrics": {"maxResults": {"type": "integer"}},
    "describe_schema": {"maxResults": {"type": "integer"}},
    "query": {
        "tierOverride": {"type": "integer"},
        "maxResults": {"type": "integer"},
        "timeoutMs": {"type": "integer"},
    },
    "translate_sparql": {},
    "rag_retrieval": {"topK": {"type": "integer"}, "minScore": {"type": "number"}},
    "graph_traversal": {"maxDepth": {"type": "integer", "default": 2}, "maxResults": {"type": "integer"}},
    "list_data_domains": {},
}


def _assert_numeric_options_are_plain(tools: dict[str, dict]) -> None:
    """``tools`` maps each of the six names to its published ``inputSchema``."""
    for name, schema in tools.items():
        numeric = {
            argument: {key: value for key, value in declared.items() if key != "title"}
            for argument, declared in schema["properties"].items()
            if '"integer"' in json.dumps(declared) or '"number"' in json.dumps(declared)
        }
        assert numeric == NUMERIC_OPTIONS[name], name
        assert not set(numeric) & set(schema.get("required", [])), name


class TestRegistration:
    async def test_the_six_names_are_kept_and_no_name_has_three_underscores(self) -> None:
        harness = _Harness()
        names = [tool.name for tool in await harness.mcp.list_tools()]
        assert sorted(names) == sorted(SERVICE_TOOL_NAMES)
        assert sorted(set(names) - set(TOOL_NAMES)) == [LIST_TOOL]
        assert not any("___" in name for name in names)

    async def test_namespace_is_optional_and_the_refused_options_are_still_declared(self) -> None:
        """Declared, so that sending one is refused by name rather than as an unknown argument."""
        harness = _Harness()
        tools = {tool.name: tool.inputSchema for tool in await harness.mcp.list_tools()}
        assert tools["query"]["required"] == ["query"]
        assert tools["translate_sparql"]["required"] == ["query"]
        assert tools["rag_retrieval"]["required"] == ["query"]
        assert tools["graph_traversal"]["required"] == ["startUri"]
        assert "required" not in tools["list_metrics"]
        assert "required" not in tools["describe_schema"]
        assert {"tierOverride", "mode", "strategy", "includeDebugInfo"} <= set(tools["query"]["properties"])
        assert not any("ctx" in schema["properties"] for schema in tools.values())

    async def test_numeric_options_are_published_as_plain_numbers(self) -> None:
        """A model given ``anyOf [integer, null]`` (default null) can send "10" as a string, which the
        calling gateway refuses by schema. Every numeric option is a bare ``integer`` / ``number`` that is not
        required: no ``anyOf``, no ``null``, no ``default: null``. This is the schema FastMCP derives from the
        real signatures, not a copy."""
        harness = _Harness()
        tools = {tool.name: tool.inputSchema for tool in await harness.mcp.list_tools()}
        assert sorted(tools) == sorted(SERVICE_TOOL_NAMES)
        _assert_numeric_options_are_plain(tools)

    async def test_nothing_configured_publishes_the_tool_list_of_before(self) -> None:
        """The six tools as the harness registers them: schema and description of each, unchanged."""
        before = json.loads(SERVICE_SCHEMAS.read_text())
        for config in (_config(), _config(default_include_properties=True)):
            listed = await _Harness(config).mcp.list_tools()
            # The seventh tool has its own tests (TestListDataDomains); the six are the stored ones.
            tools = [tool for tool in listed if tool.name != LIST_TOOL]
            assert len(listed) == len(tools) + 1
            assert {tool.name: tool.inputSchema for tool in tools} == {
                name: tool["inputSchema"] for name, tool in before.items()
            }
            assert {tool.name: tool.description for tool in tools} == {
                name: tool["description"] for name, tool in before.items()
            }

    async def test_a_configured_false_is_what_the_tool_list_says(self) -> None:
        """A model reads the default from the schema and the description; both say what the endpoint does.
        Nothing else in the list changes, and what the tool accepts does not change at all."""
        before = json.loads(SERVICE_SCHEMAS.read_text())
        harness = _Harness(_config(default_include_properties=False))
        tools = {tool.name: tool for tool in await harness.mcp.list_tools()}
        for name in TOOL_NAMES:
            if name != "describe_schema":
                assert tools[name].inputSchema == before[name]["inputSchema"], name
                assert tools[name].description == before[name]["description"], name
        expected = json.loads(json.dumps(before["describe_schema"]["inputSchema"]))
        assert expected["properties"]["includeProperties"] == {
            "default": True,
            "title": "Includeproperties",
            "type": "boolean",
        }
        expected["properties"]["includeProperties"]["default"] = False
        assert tools["describe_schema"].inputSchema == expected
        was = "includeProperties: Whether to include properties for each class (default True)."
        now = "includeProperties: Whether to include properties for each class (default False on this endpoint)."
        assert was in before["describe_schema"]["description"]
        assert tools["describe_schema"].description == before["describe_schema"]["description"].replace(was, now)
        # Listing twice does not change it again, and an undeclared argument is still refused by name.
        again = {tool.name: tool for tool in await harness.mcp.list_tools()}
        assert again["describe_schema"].inputSchema == expected
        with pytest.raises(ToolError, match="Unknown argument for describe_schema: properties"):
            await harness.call("describe_schema", {"properties": False})

    def test_a_missing_stock_tool_is_an_error(self) -> None:
        with pytest.raises(ValueError, match="graph_traversal"):
            service_tools.ServiceTools(
                _config(),
                {name: None for name in TOOL_NAMES[:-1]},  # type: ignore[misc]
            )


# ── The server module ───────────────────────────────────────────────────────


def _profile(global_roles: list[str] | None = None) -> ResolvedProfile:
    return ResolvedProfile(
        namespace=NS,
        user_id=PRINCIPAL,
        global_roles=global_roles or [],
        resource_roles=[{"role": "mcp-service-reader", "resourceUID": NS}],
    )


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> ServiceConfig:
    config = _config()
    monkeypatch.setattr(server, "service_config", config)
    monkeypatch.setattr(server.config, "auth_enabled", True)
    return config


class TestServerInServiceMode:
    async def test_without_a_verified_user_no_grant_is_resolved_whatever_the_request_says(
        self, monkeypatch: pytest.MonkeyPatch, service: ServiceConfig
    ) -> None:
        """The second place that refuses a call that names nobody (the service tool is the first): the
        stock tools' own resolver."""
        seen: list[tuple] = []

        async def resolve_grant(caller: CallerIdentity, namespace_id: str, *, cedar_action: str | None) -> Any:
            seen.append((caller, namespace_id, cedar_action))
            return _profile()

        def no_token_reading(*_: Any) -> Any:
            raise AssertionError("the request's token must not be read in service mode")

        monkeypatch.setattr(server, "resolve_grant", resolve_grant)
        monkeypatch.setattr(server, "extract_caller_identity", no_token_reading)
        monkeypatch.setattr(server, "inbound_authorization", no_token_reading)
        ctx = _Ctx({"authorization": "Bearer forged", "x-amzn-bedrock-agentcore-runtime-custom-coa-user-token": "x"})
        with pytest.raises(ServiceRefusal) as caught:
            await server._resolve_caller_and_profile(NS, ctx, cedar_action="query")
        assert caught.value.reason == "user_token_missing"
        assert str(caught.value).startswith("coa.identity.no_user: ")
        assert seen == []

    async def test_with_a_verified_user_the_grant_is_that_users(
        self, monkeypatch: pytest.MonkeyPatch, service: ServiceConfig
    ) -> None:
        seen: list[tuple] = []

        async def resolve_grant(caller: CallerIdentity, namespace_id: str, *, cedar_action: str | None) -> Any:
            seen.append((caller.user_id, caller.email, caller.roles, namespace_id, cedar_action))
            return _profile()

        monkeypatch.setattr(server, "resolve_grant", resolve_grant)
        acting_as = current_call_identity.set(a_user(groups=("launchpad-users",)))
        try:
            caller, profile = await server._resolve_caller_and_profile(NS, _Ctx(), cedar_action="query")
        finally:
            current_call_identity.reset(acting_as)
        assert seen == [(USER_SUB, USER_EMAIL, ["launchpad-users"], NS, "query")]
        assert (caller.user_id, profile["userId"], profile["idpGroups"]) == (USER_SUB, USER_EMAIL, ["launchpad-users"])

    def test_the_token_for_serve_is_the_users_and_there_is_no_service_token(
        self, monkeypatch: pytest.MonkeyPatch, service: ServiceConfig
    ) -> None:
        # nobody named: refused, and the request's own header is of no use
        for ctx in (_Ctx({"authorization": "Bearer from-the-request"}), None):
            with pytest.raises(ServiceRefusal) as caught:
                server._extract_bearer_token(ctx)
            assert caught.value.reason == "user_token_missing"
        acting_as = current_call_identity.set(a_user())
        try:
            assert server._extract_bearer_token(_Ctx({"authorization": "Bearer from-the-request"})) == "user-token"
        finally:
            current_call_identity.reset(acting_as)
        # the module builds no token of the service principal at all
        assert not hasattr(server, "ServiceToken") and not hasattr(server, "_get_service_token")

    def test_one_serve_session_whatever_the_mcp_session(self, service: ServiceConfig) -> None:
        caller = CallerIdentity(user_id=PRINCIPAL, agent_id=None, namespaces=[], roles=[], raw_claims={})
        ids = {
            server._cm_runtime_session_id(_Ctx({"mcp-session-id": session} if session else {}), caller, NS)
            for session in (None, "a", "b", "c")
        }
        assert ids == {derive_runtime_session_id(PRINCIPAL, mcp_session_id=None, namespace_id=NS)}

    def test_a_pool_of_serve_sessions_is_bounded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(server, "service_config", _config(cm_sessions=2))
        caller = CallerIdentity(user_id=PRINCIPAL, agent_id=None, namespaces=[], roles=[], raw_claims={})
        ids = {server._cm_runtime_session_id(_Ctx({"mcp-session-id": f"s{i}"}), caller, NS) for i in range(100)}
        assert len(ids) == 2

    async def test_a_real_stock_tool_runs_as_the_verified_user_end_to_end(
        self, monkeypatch: pytest.MonkeyPatch, service: ServiceConfig
    ) -> None:
        """The service ``query`` over the real stock ``query``: identity, token, session and options together."""
        sent: dict[str, Any] = {}

        async def resolve_grant(caller: CallerIdentity, namespace_id: str, *, cedar_action: str | None) -> Any:
            return _profile()

        async def execute_query(
            cm: Any, text: str, namespace_id: str, profile: dict, token: str, **options: Any
        ) -> dict:
            sent.update(text=text, namespace=namespace_id, profile=profile, token=token, **options)
            return {"result": {"answer": 42}}

        monkeypatch.setattr(server, "resolve_grant", resolve_grant)
        monkeypatch.setattr(server, "_get_cm_client", lambda: object())
        monkeypatch.setattr(server.execution, "execute_query", execute_query)
        journal: list[str] = []
        mcp = ServiceFastMCP(service, name="coa", stateless_http=True)
        mcp.add_tool(server.query, name="query")
        for name in TOOL_NAMES:
            if name != "query":
                mcp.add_tool(getattr(server, name), name=name)
        register_service_tools(
            mcp,
            service,
            stock={name: getattr(server, name) for name in TOOL_NAMES},
            gate=_Gate(journal),  # type: ignore[arg-type]
            verifier=_Verifier(journal),  # type: ignore[arg-type]
        )
        with structlog.testing.capture_logs() as logs:
            result = await mcp.call_tool("query", {"query": "total paid orders"})
        assert json.loads(result[0][0].text) == {"result": {"answer": 42}}  # type: ignore[index]
        assert journal == ["gate", "user"]
        assert sent["token"] == "user-token"  # noqa: S105
        assert sent["namespace"] == NS
        assert sent["profile"]["userId"] == USER_EMAIL
        assert sent["profile"]["idpGroups"] == []
        assert sent["include_debug_info"] is False
        assert (sent["max_results"], sent["timeout_ms"]) == (200, 45_000)
        assert (sent["mode"], sent["strategy"], sent["tier_override"]) == (None, None, None)
        assert sent["runtime_session_id"] == derive_runtime_session_id(USER_SUB, mcp_session_id=None, namespace_id=NS)
        events = [entry["event"] for entry in logs]
        assert "mcp_tool_invocation" in events
        assert "mcp_service_call" in events
        stock_line = next(entry for entry in logs if entry["event"] == "mcp_tool_invocation")
        assert stock_line["user_id"] == USER_SUB


class TestNoGrantThroughTheRealStockTools:
    """End to end: the real grant resolver finds no grant, each real stock tool passes that on, and the
    service line says ``refused`` / ``no_grant`` with the caller's message unchanged."""

    @pytest.mark.parametrize("tool", TOOL_NAMES)
    async def test_no_grant_is_a_refusal_on_every_tool(
        self, monkeypatch: pytest.MonkeyPatch, service: ServiceConfig, tool: str
    ) -> None:
        from coa_serve.role_resolver import ResolvedProfile as ServeProfile

        monkeypatch.setattr(
            "coa_serve.role_resolver.resolve_profile", lambda **_: ServeProfile(user_id=USER_SUB, groups=[])
        )
        journal: list[str] = []
        mcp = ServiceFastMCP(service, name="coa", stateless_http=True)
        for name in TOOL_NAMES:
            mcp.add_tool(getattr(server, name), name=name)
        register_service_tools(
            mcp,
            service,
            stock={name: getattr(server, name) for name in TOOL_NAMES},
            gate=_Gate(journal),  # type: ignore[arg-type]
            verifier=_Verifier(journal),  # type: ignore[arg-type]
        )
        with structlog.testing.capture_logs() as logs, pytest.raises(ToolError) as caught:
            await mcp.call_tool(tool, MINIMAL[tool])
        # The user holds nothing here: the code says so. The resolver's text ("User '<subject>' has no
        # grants on namespace '<id>' ...") stays in the log.
        assert str(caught.value) == f"Error executing tool {tool}: {NOT_AUTHORIZED_TEXT}"
        assert any(USER_SUB in json.dumps(entry, default=str) for entry in logs if entry["event"] != "mcp_service_call")
        assert journal == ["gate", "user"]
        (line,) = _audit(logs)
        assert (line["tool"], line["outcome"], line["reason"]) == (tool, "refused", "no_grant")


def _service_over_the_real_stock_tools(service: ServiceConfig, journal: list) -> ServiceFastMCP:
    mcp = ServiceFastMCP(service, name="coa", stateless_http=True)
    for name in TOOL_NAMES:
        mcp.add_tool(getattr(server, name), name=name)
    register_service_tools(
        mcp,
        service,
        stock={name: getattr(server, name) for name in TOOL_NAMES},
        gate=_Gate(journal),  # type: ignore[arg-type]
        verifier=_Verifier(journal),  # type: ignore[arg-type]
    )
    return mcp


class TestServeRefusalThroughTheRealStockTools:
    """End to end: serve's own answer says 403, the real execution helper and the real stock tool pass it
    on, and the service line says ``refused`` / ``cm_denied`` with the caller's message as it was."""

    @pytest.fixture
    def granted(self, monkeypatch: pytest.MonkeyPatch, service: ServiceConfig) -> ServiceConfig:
        async def resolve_grant(caller: CallerIdentity, namespace_id: str, *, cedar_action: str | None) -> Any:
            return _profile()

        monkeypatch.setattr(server, "resolve_grant", resolve_grant)
        return service

    @pytest.mark.parametrize("tool", ["query", "translate_sparql", "rag_retrieval", "graph_traversal"])
    async def test_a_403_in_serves_answer_is_a_refusal_on_every_tool_that_calls_serve(
        self, monkeypatch: pytest.MonkeyPatch, granted: ServiceConfig, tool: str
    ) -> None:
        class Serve:
            async def invoke(self, payload: dict, token: str, *, runtime_session_id: str | None = None) -> dict:
                return {"error": "AccessDeniedError", "message": "Access denied", "requestId": "r", "statusCode": 403}

        monkeypatch.setattr(server, "_get_cm_client", lambda: Serve())
        journal: list[str] = []
        mcp = _service_over_the_real_stock_tools(granted, journal)
        with structlog.testing.capture_logs() as logs, pytest.raises(ToolError) as caught:
            await mcp.call_tool(tool, MINIMAL[tool])
        assert str(caught.value) == f"Error executing tool {tool}: CM 403: Access denied"
        assert journal == ["gate", "user"]
        (line,) = _audit(logs)
        assert (line["tool"], line["outcome"], line["reason"]) == (tool, "refused", "cm_denied")

    @pytest.mark.parametrize(
        ("status", "message"),
        [
            (400, "Invalid request payload"),
            (401, "No verified user token"),
            (404, "Namespace 'x' not found"),
            (502, "Unable to verify access"),
            (504, "Query resolution timed out"),
        ],
    )
    async def test_another_status_in_serves_answer_is_an_error(
        self, monkeypatch: pytest.MonkeyPatch, granted: ServiceConfig, status: int, message: str
    ) -> None:
        class Serve:
            async def invoke(self, payload: dict, token: str, *, runtime_session_id: str | None = None) -> dict:
                return {"error": "Whatever", "message": message, "statusCode": status}

        monkeypatch.setattr(server, "_get_cm_client", lambda: Serve())
        mcp = _service_over_the_real_stock_tools(granted, [])
        with structlog.testing.capture_logs() as logs, pytest.raises(ToolError) as caught:
            await mcp.call_tool("query", MINIMAL["query"])
        # A call that ran out of time is the one whose text goes on: the calling agent's model reads it, and
        # must not take "no answer" for "no such data".
        told = f"{message}. {TIMEOUT_HINT}" if status == 504 else message
        assert str(caught.value) == f"Error executing tool query: CM {status}: {told}"
        (line,) = _audit(logs)
        assert (line["outcome"], line["reason"]) == ("error", "ValueError")

    async def test_a_rejected_page_token_through_the_real_list_metrics(
        self, monkeypatch: pytest.MonkeyPatch, granted: ServiceConfig
    ) -> None:
        """The real stock ``list_metrics`` over the real Lambda client, whose Lambda answers as the metric
        service does for a token it did not mint."""
        from coa_mcp.clients.lambda_client import LambdaClient

        class Payload:
            def read(self) -> bytes:
                return json.dumps({"statusCode": 400, "body": json.dumps({"message": "Invalid nextToken"})}).encode()

        client = LambdaClient.__new__(LambdaClient)
        monkeypatch.setattr(client, "_invoke_sync", lambda *_: {"Payload": Payload()}, raising=False)
        monkeypatch.setattr(server, "_get_lambda_client", lambda: client)
        mcp = _service_over_the_real_stock_tools(granted, [])
        with structlog.testing.capture_logs() as logs, pytest.raises(ToolError) as caught:
            await mcp.call_tool("list_metrics", {"nextToken": "made-up"})
        assert "Lambda returned 400" in str(caught.value)
        assert "Invalid nextToken" in str(caught.value)
        (line,) = _audit(logs)
        assert (line["tool"], line["outcome"], line["reason"]) == ("list_metrics", "refused", "invalid_argument")


def _import_server(env: dict[str, str], body: str) -> subprocess.CompletedProcess:
    """Import ``coa_mcp.server`` in a fresh interpreter with ``env``; AWS and the network are unreachable."""
    clean = {key: value for key, value in os.environ.items() if not key.startswith(("MCP_SERVICE_", "SCL_"))}
    clean.update(
        {
            "AWS_EC2_METADATA_DISABLED": "true",
            "AWS_CONFIG_FILE": os.devnull,
            "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
            "AWS_REGION": "cn-northwest-1",
        }
    )
    for key in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_PROFILE"):
        clean.pop(key, None)
    clean.update(env)
    script = (
        "import asyncio, json, socket\n"
        "def _no_network(*a, **k):\n"
        "    raise AssertionError('network use at import or tools/list')\n"
        "socket.socket.connect = _no_network\n"
        "socket.getaddrinfo = _no_network\n"
        "from coa_mcp import server\n" + body
    )
    return subprocess.run(  # noqa: S603 - fixed interpreter and script
        [sys.executable, "-c", script], env=clean, capture_output=True, text=True, timeout=120, check=False
    )


_DUMP = (
    "tools = asyncio.run(server.mcp.list_tools())\n"
    "print(json.dumps({t.name: {'description': t.description, 'inputSchema': t.inputSchema, "
    "'outputSchema': t.outputSchema} for t in tools}, sort_keys=True))\n"
)


class TestServerStartUp:
    def test_every_stock_tool_has_a_service_version(self) -> None:
        """A tool added to server.py later would be registered unwrapped on a service runtime: wrap it first."""
        stock = _import_server({}, _DUMP)
        service = _import_server(SERVICE_ENV, _DUMP)
        assert stock.returncode == 0, stock.stderr
        assert service.returncode == 0, service.stderr
        assert sorted(json.loads(stock.stdout)) == sorted(TOOL_NAMES)
        assert sorted(json.loads(service.stdout)) == sorted(SERVICE_TOOL_NAMES)

    def test_without_the_variable_the_tools_are_the_stock_tools_exactly(self) -> None:
        """The snapshot holds the stock tools: what the server publishes when service mode is off."""
        done = _import_server({}, "print(type(server.mcp).__name__, server.service_config)\n" + _DUMP)
        assert done.returncode == 0, done.stderr
        kind, dumped = done.stdout.strip().split("\n")
        assert kind == "FastMCP None"
        assert json.loads(dumped) == json.loads(STOCK_SCHEMAS.read_text())

    def test_the_other_service_variables_alone_change_nothing(self) -> None:
        env = {key: value for key, value in SERVICE_ENV.items() if key != "MCP_SERVICE_PRINCIPAL"}
        done = _import_server(env, _DUMP)
        assert done.returncode == 0, done.stderr
        assert json.loads(done.stdout) == json.loads(STOCK_SCHEMAS.read_text())

    def test_the_deployed_registration_asks_the_grant_resolver(self) -> None:
        """A deployed endpoint passes ``may_view``: without it a call that names nothing reads the pinned one."""
        done = _import_server(
            SERVICE_ENV,
            "tools = server.mcp._tool_manager\n"
            "print(json.dumps({name: tools.get_tool(name).fn.__self__._may_view is server._service_caller_may_view"
            f" for name in {sorted(SERVICE_TOOL_NAMES)!r}}}))\n",
        )
        assert done.returncode == 0, done.stderr
        assert json.loads(done.stdout) == dict.fromkeys(SERVICE_TOOL_NAMES, True)

    def test_service_mode_starts_and_lists_tools_without_touching_anything(self) -> None:
        """No secret, no identity provider, no table at start-up, ``initialize`` or ``tools/list``."""
        done = _import_server(
            SERVICE_ENV,
            "import boto3\n"
            "print(type(server.mcp).__name__)\n"
            + _DUMP
            + "print(hasattr(server, '_service_token'), server._cm_client is None, server._lambda_client is None)\n",
        )
        assert done.returncode == 0, done.stderr
        kind, dumped, untouched = done.stdout.strip().split("\n")
        assert kind == "ServiceFastMCP"
        assert untouched == "False True True"  # no service token is built; no client built
        tools = json.loads(dumped)
        assert sorted(tools) == sorted(SERVICE_TOOL_NAMES)
        assert not any("___" in name for name in tools)
        assert tools["query"]["inputSchema"]["required"] == ["query"]
        stock = json.loads(STOCK_SCHEMAS.read_text())
        assert tools["query"]["inputSchema"] != stock["query"]["inputSchema"]
        # The schema the deployed server publishes (server.py's own registration), not the harness's.
        _assert_numeric_options_are_plain({name: tool["inputSchema"] for name, tool in tools.items()})

    @pytest.mark.parametrize("env", [{}, SERVICE_ENV], ids=["stock", "service"])
    def test_every_tool_is_marked_read_only_in_the_answer_to_tools_list(self, env: dict[str, str]) -> None:
        """A client that finds no ``readOnlyHint`` treats the tool as one that writes and asks a person before
        every call. Read off the JSON the server sends for ``tools/list`` (the low-level handler's result,
        serialised as the session serialises it), in both modes. ``destructiveHint`` / ``idempotentHint``
        mean something only for a tool that writes, so they are absent."""
        done = _import_server(
            env,
            "from mcp import types\n"
            "handler = server.mcp._mcp_server.request_handlers[types.ListToolsRequest]\n"
            "answer = asyncio.run(handler(types.ListToolsRequest(method='tools/list')))\n"
            "wire = answer.model_dump(by_alias=True, mode='json', exclude_none=True)\n"
            "print(json.dumps({t['name']: t.get('annotations') for t in wire['tools']}))\n",
        )
        assert done.returncode == 0, done.stderr
        annotations = json.loads(done.stdout)
        assert sorted(annotations) == sorted(SERVICE_TOOL_NAMES if env else TOOL_NAMES)
        for name, given in annotations.items():
            assert given == {"readOnlyHint": True, "openWorldHint": False}, name

    def test_the_deployed_server_publishes_the_tool_list_of_before_unless_the_default_is_configured(self) -> None:
        """server.py's own registration, in a fresh interpreter. Without ``MCP_SERVICE_DEFAULT_INCLUDE_PROPERTIES``
        (an unchanged deployment) and with ``true``: exactly the stored tool list. With ``false``: the one
        default and the one sentence."""
        before = json.loads(SERVICE_SCHEMAS.read_text())
        for env in ({}, {INCLUDE_PROPERTIES_ENV: "true"}):
            done = _import_server({**SERVICE_ENV, **env}, _DUMP)
            assert done.returncode == 0, done.stderr
            published = json.loads(done.stdout)
            assert published.pop(LIST_TOOL)["inputSchema"]["properties"] == {}
            assert published == before
        done = _import_server({**SERVICE_ENV, INCLUDE_PROPERTIES_ENV: "false"}, _DUMP)
        assert done.returncode == 0, done.stderr
        tools = json.loads(done.stdout)
        tools.pop(LIST_TOOL)
        changed = tools.pop("describe_schema")
        unchanged = {name: tool for name, tool in before.items() if name != "describe_schema"}
        assert tools == unchanged
        assert changed["inputSchema"]["properties"]["includeProperties"]["default"] is False
        assert "(default False on this endpoint)" in changed["description"]
        assert "(default True)" not in changed["description"]

    @pytest.mark.parametrize(
        ("env", "named"),
        [
            ({INCLUDE_PROPERTIES_ENV: "sometimes"}, INCLUDE_PROPERTIES_ENV),
            ({"SCL_AUTH_ENABLED": "false"}, "SCL_AUTH_ENABLED"),
            ({"MCP_SERVICE_RATE_TABLE": ""}, "MCP_SERVICE_RATE_TABLE"),
            ({"MCP_SERVICE_RUNTIME_ARN_PARAMETER": ""}, "MCP_SERVICE_RUNTIME_ARN_PARAMETER"),
            ({"MCP_SERVICE_RUNTIME_NAME": ""}, "MCP_SERVICE_RUNTIME_NAME"),
            ({"MCP_SERVICE_CA_PARAMETER": ""}, "MCP_SERVICE_CA_PARAMETER"),
            ({"MCP_SERVICE_USER_ISSUER": ""}, "MCP_SERVICE_USER_ISSUER"),
            ({"MCP_SERVICE_USER_AUDIENCE": ""}, "MCP_SERVICE_USER_AUDIENCE"),
            ({"MCP_SERVICE_USER_AUTHORIZED_PARTIES": ""}, "MCP_SERVICE_USER_AUTHORIZED_PARTIES"),
        ],
    )
    def test_a_half_configured_service_runtime_refuses_to_start(self, env: dict, named: str) -> None:
        done = _import_server({**SERVICE_ENV, **env}, "print('started')\n")
        assert done.returncode != 0
        assert "started" not in done.stdout
        assert named in done.stderr
