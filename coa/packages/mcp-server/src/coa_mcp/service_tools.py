# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The tools a service runtime offers (see ``coa_mcp.service_mode``): the six stock tools, and a list.

Each tool here replaces the stock tool of the same name, and only in service mode. The
order inside every one of them is fixed:

1. the control item, read once (``CallGate.control``): the kill switch, the runtime the
   resource policy was verified for, the namespace pin and the limits. An endpoint that
   is not enabled, or that has no pin, refuses here whatever the call asks for;
2. the namespace pin — the first check of what the call asks for, before any argument
   is looked at and before any grant is looked up;
3. the option allow-list;
4. the per-instance concurrency bound;
5. the shared counters (calls per minute and per day, ``CallGate.admit``), counted for
   the service identity whoever the call is for. A call refused by 1 to 4 is not counted;
6. for whom the call is made (``coa_mcp.end_user``): a user's token in the request's
   ``_meta`` is verified here, and a token that does not verify is a refusal - the call
   never falls back to the service principal. Without a token the call is refused too
   (``user_token_missing``): nothing here runs as the service principal;
7. the stock tool, which resolves that user's grant and does the work,
   under a bound on how long it may take. No grant on the namespace, or an action the
   grant does not allow, is a refusal like the ones above (``no_grant``,
   ``action_denied``); so is a 403 in serve's own answer (``cm_denied``: serve refused
   the request, or could not decide it - the two cannot be told apart here) and a
   page token the metric service rejects (``invalid_argument``). Anything else the
   stock tool raises is an error. See ``_refusal_reason``.

Every refusal and every completed call writes one ``mcp_service_call`` line, which the
alarms are built on. The stock tools are called, not copied, so what a grant allows and
what is withheld from a schema-blind role stay decided in one place.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Annotated, Any

import structlog
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ContentBlock
from mcp.types import Tool as PublishedTool
from pydantic import Field

from .auth.grant_resolver import GrantDeniedError, GrantResolutionError
from .clients.context_manager import (
    RUNTIME_SESSION_HEADER,
    STREAM_RETRIES_NOTE,
    TIMEOUT_HINT,
    ContextManagerDeniedError,
    cm_call_notes,
)
from .clients.lambda_client import LambdaApiError
from .end_user import (
    CALLER_REF_META_KEY,
    NO_USER_REASON,
    NO_USER_REASON_NOT_STATED,
    NOT_AUTHORIZED_CODE,
    CallIdentity,
    EndUserVerifier,
    caller_ref_of,
    current_call_identity,
    request_meta,
)
from .service_mode import (
    LIST_TOOL_NAME,
    CallGate,
    ConcurrencyBound,
    NamespaceNames,
    ServiceConfig,
    ServiceControl,
    ServiceRefusal,
    bounded_limit,
    check_query_options,
    default_limit,
    namespace_to_choose,
    pinned_namespace,
)
from .tools import READ_ONLY

logger = structlog.get_logger(__name__)

AUDIT_EVENT = "mcp_service_call"
TOOL_NAMES = ("list_metrics", "describe_schema", "query", "translate_sparql", "rag_retrieval", "graph_traversal")
# The seventh tool exists on a service runtime only: which of the data domains this
# endpoint serves the user of the call may use. It has no stock tool behind it.
LIST_TOOL = LIST_TOOL_NAME
SERVICE_TOOL_NAMES = (*TOOL_NAMES, LIST_TOOL)
# How long listing may take: one grant lookup and one name read per open namespace, ten at most.
_LIST_WAIT_S = 20.0
_LIST_HINT = "Pass the namespaceId of one of these as the namespaceId argument of the other tools."
_LIST_EMPTY_HINT = (
    "None of the data domains that are open to agents is one this user has been granted. "
    "The owner of a data domain grants access on its Permissions page in the console."
)
# The answer of a tool call that did not name a data domain by its ID: not a failed call, a
# choice for the calling model. Data is read only by a call that carries the ID, so that a tool
# policy on the gateway, which reads the call's arguments, sees which data domain is read.
_CHOICE_HINT = (
    "No data was read: data is read only when namespaceId is the ID of a data domain. "
    "Repeat the call with the namespaceId of the data domain the question is about; "
    "if the question does not say which, ask the user."
)
_CHOICE_EMPTY_HINT = f"No data was read. {_LIST_EMPTY_HINT}"
# Said in front of the hint when the value given is the name of one of the listed data domains.
_MATCHED_HINT = "The value given is the {by} of the data domain with namespaceId {namespace_id}. "
# What of the value a call gave is kept on its audit line when no namespace was decided from it.
_REQUESTED_LIMIT = 128

# How much longer than the budget given to serve this runtime waits for serve's own
# graceful answer. MCP_SERVICE_MAX_TIMEOUT_MS plus this must stay under the point where
# the calling chain cuts a call.
_SERVE_WAIT_GRACE_S = 2.0
_RAG_DEFAULT_TOP_K = 10
_LOGGED_TEXT_LIMIT = 128
_HTTP_BAD_REQUEST = 400

StockTool = Callable[..., Awaitable[str]]
# Whether the verified user of the call in progress may view a namespace: the real grant
# resolver's answer (``server._service_caller_may_view``). Raises when it cannot be had.
MayView = Callable[[str], Awaitable[bool]]


def _published_as(json_type: str) -> Callable[[dict[str, Any]], None]:
    """Publish an optional numeric argument as a bare ``{"type": json_type}`` that is not required.

    FastMCP derives a tool's input schema from its signature, and ``int | None = None``
    comes out as ``anyOf [integer, null]`` with ``default: null``. A model given that can
    send ``"10"`` as a string; the calling gateway refuses it by schema, the model tries
    again without the argument and gets an unbounded answer.
    Only the published schema changes: the argument may still be left out, and ``null``
    still means left out.
    """

    def publish(schema: dict[str, Any]) -> None:
        schema.pop("anyOf", None)
        schema.pop("default", None)
        schema["type"] = json_type

    return publish


def _published_with_default_true(schema: dict[str, Any]) -> None:
    """Publish ``bool | None = None`` as ``{"type": "boolean", "default": true}``, the schema of ``bool = True``."""
    schema.pop("anyOf", None)
    schema["type"] = "boolean"
    schema["default"] = True


OptionalInt = Annotated[int | None, Field(json_schema_extra=_published_as("integer"))]
OptionalNumber = Annotated[float | None, Field(json_schema_extra=_published_as("number"))]
# describe_schema's includeProperties. ``None`` is how the tool knows the caller did not
# say; the published schema is that of ``bool = True``. An endpoint configured
# to leave properties out by default publishes that instead (``ServiceFastMCP.list_tools``).
IncludeProperties = Annotated[bool | None, Field(json_schema_extra=_published_with_default_true)]
_INCLUDE_PROPERTIES_TOOL = "describe_schema"
_INCLUDE_PROPERTIES_STOCK_TEXT = "(default True)"
_INCLUDE_PROPERTIES_CONFIGURED_TEXT = "(default False on this endpoint)"


def _refusal_reason(tool: str, exc: Exception) -> str | None:
    """The refusal code when what a stock tool raised means "not allowed" or "not accepted"; else ``None``.

    Told by type, never by the text of the message:

    * A stock tool passes the grant resolver's error and the Context Manager's on as
      ``ValueError(text) from error``. The cause's type says whether the answer was "no":
      ``GrantDeniedError`` (no grant on the namespace, or an action the grant does not
      allow) and ``ContextManagerDeniedError`` (serve's own response said 403: namespace
      admission, a metric outside the grant, the SQL firewall, including its fail-closed
      cases - and also serve being unable to evaluate its policies at all, which serve
      answers with the same 403. So ``cm_denied`` on every call is an outage of serve's
      authorization, not a caller; nothing typed tells the two apart here). A plain
      ``ContextManagerError`` is a failure whatever its status: an HTTP 403 of the
      invocation is AgentCore refusing this runtime; 401 is this runtime's own token; 404
      is a pinned namespace that does not exist or a pinned tier without a result; 400
      covers a query serve will not take and a translation that failed alike, and nothing
      but the text would tell them apart; serve sends no 422 and no 429.
    * ``list_metrics`` lets the Lambda client's error through as it is. The metric
      service's list handler answers 400 for a request parameter it will not accept and
      for nothing else, and the only one a service caller controls is ``nextToken`` (a
      token that service did not mint). ``describe_schema``'s backend passes on whatever
      the ontology engine answered, so its statuses are not decided here.
    """
    cause = exc.__cause__
    if isinstance(cause, GrantDeniedError | ContextManagerDeniedError):
        return cause.reason
    if tool == "list_metrics" and isinstance(exc, LambdaApiError) and exc.status_code == _HTTP_BAD_REQUEST:
        return "invalid_argument"
    return None


# The data domain IS open to agents (the pin was passed); the user's grant in it does not
# allow the call. Said apart from "not open to agents", which another person mends.
_NOT_AUTHORIZED_TEXT = (
    f"{NOT_AUTHORIZED_CODE}: the user may not do this in this data domain. "
    "The data domain is open to agents; what this user may do in it is decided by the user's grant, "
    "which its owner gives or changes on its Permissions page in the console"
)
_GRANT_UNREADABLE_TEXT = "The grant for this call could not be read; try again later"


def _grant_refusal_text(*, denied: bool) -> str:
    """What the caller is told when the grant resolver said no, or could not say: no subject, no namespace id."""
    return _NOT_AUTHORIZED_TEXT if denied else _GRANT_UNREADABLE_TEXT


def _matched(value: str | None, visible: list[dict[str, str]], control: ServiceControl) -> tuple[str, str] | None:
    """Which listed data domain ``value`` names, and by what: ``(namespace ID, "name" | "displayName")``.

    Only the data domains this user may view are looked at, and only the whole value. The name
    (the identifier, unique and fixed when the data domain is made) is looked at first: its own
    record's, or the one recorded when it was opened. Then the display name, which its owner may
    change at any time. Each must name exactly one listed data domain.
    """
    if not value:
        return None
    for key in ("name", "displayName"):
        hits = [
            entry["namespaceId"]
            for entry in visible
            if value in (entry.get(key), control.labels.get(entry["namespaceId"], {}).get(key))
        ]
        if len(hits) == 1:
            return hits[0], key
    return None


def _requested_shown(value: object) -> str | None:
    """What a call gave as ``namespaceId``, for its audit line: printable characters only, clipped."""
    shown = "".join(ch for ch in str(value) if ch.isprintable())[:_REQUESTED_LIMIT] if value is not None else ""
    return shown or None


def _clip(value: object) -> str:
    return str(value)[:_LOGGED_TEXT_LIMIT]


def _request_ids(ctx: Any) -> dict[str, str | None]:
    """What identifies this call in other logs: the MCP session, the runtime session, the request."""
    headers: Any = {}
    try:
        request = ctx.request_context.request
        if request is not None and hasattr(request, "headers"):
            headers = request.headers
    except (AttributeError, ValueError, LookupError):
        pass

    def header(name: str) -> str | None:
        value = (headers.get(name) or "").strip()
        return _clip(value) if value else None

    return {
        "mcp_session_id": header("mcp-session-id"),
        "runtime_session_id": header(RUNTIME_SESSION_HEADER.lower()),
        "request_id": header("x-amzn-requestid"),
    }


def audit_service_call(
    config: ServiceConfig,
    tool: str,
    ctx: Any,
    *,
    namespace: str | None,
    outcome: str,
    reason: str | None = None,
    started: float | None = None,
    result_chars: int | None = None,
    default_max_results: int | None = None,
    default_include_properties: bool | None = None,
    identity: CallIdentity | None = None,
    cm_stream_retries: int | None = None,
    namespace_requested: str | None = None,
) -> None:
    """One line per tool call on a service runtime. ``outcome`` is ``ok``, ``refused`` or ``error``.

    ``cm_stream_retries`` is how many times serve's response ended before its first event and
    the call was sent to serve again (``clients.context_manager``); ``None`` when that did not
    happen. The line is still one per tool call: its ``outcome`` is the last attempt's and its
    ``duration_ms`` covers all of them.

    ``identity`` is for whom the call was carried out, once that is decided: ``identity``
    is ``user`` with ``end_user`` (the verified subject), ``end_user_email`` and
    ``user_token_form`` (``sealed``: the token arrived encrypted for this runtime; ``clear``:
    as it is); all four are ``None`` on a line written before that point (the pin, the allow-list, the
    gate), when the call carried no token (``reason`` ``user_token_missing``) or when its
    token was refused - an unverified token names nobody.
    ``caller_agent_id``, ``caller_session_id``, ``caller_turn`` and ``caller_entry`` are
    the calling application's own labels, on every line, verified by nothing;
    ``no_user_reason`` is its stated reason for sending no token.

    ``default_max_results`` is the result size this endpoint chose because the caller named
    none (describe_schema and graph_traversal); ``None`` when the caller named one or the
    tool has no such default. ``default_include_properties`` is likewise the
    ``includeProperties`` this endpoint chose because the caller did not say
    (describe_schema); ``None`` when the caller said, and for every other tool.

    ``namespace_requested`` is what the call gave as ``namespaceId`` when no namespace was
    decided from it (``namespace`` is ``None``): a data domain's name, or anything else that is
    not a pinned namespace ID. Printable characters only, at most 128.
    """
    log = logger.info if outcome == "ok" else logger.warning
    caller_ref = (
        identity.caller_ref if identity is not None else caller_ref_of(request_meta(ctx).get(CALLER_REF_META_KEY))
    )
    user = None if identity is None else identity.user
    log(
        AUDIT_EVENT,
        tool=tool,
        namespace=None if namespace is None else _clip(namespace),
        namespace_requested=namespace_requested,
        principal=config.principal,
        identity=None if identity is None else identity.kind,
        end_user=None if user is None else user.sub,
        end_user_email=None if user is None else user.email,
        user_token_form=None if identity is None else identity.token_form,
        caller_agent_id=caller_ref.agent_id,
        caller_session_id=caller_ref.session_id,
        caller_turn=caller_ref.turn,
        caller_entry=caller_ref.entry,
        # A call refused for carrying no token always has a reason on its line: the
        # caller's, or "not_stated" (a runtime without the carrier, an agent's peer).
        no_user_reason=_no_user_reason(identity, caller_ref, reason),
        outcome=outcome,
        reason=reason,
        duration_ms=None if started is None else int((time.perf_counter() - started) * 1000),
        result_chars=result_chars,
        default_max_results=default_max_results,
        default_include_properties=default_include_properties,
        cm_stream_retries=cm_stream_retries,
        **_request_ids(ctx),
    )


def _no_user_reason(identity: CallIdentity | None, caller_ref: Any, reason: str | None) -> str | None:
    """Why the call names no user, for the audit line.

    For a user's call: none. For a call refused because it carried no token: what the
    caller stated, else ``not_stated`` - never empty, so that counting those lines by
    reason has no nameless class. Before it is decided for whom the call is (the pin, the
    allow-list, the gate) and when a token was refused: only what the caller stated.
    """
    if identity is not None:
        return None
    if reason == NO_USER_REASON:
        return caller_ref.no_user_reason or NO_USER_REASON_NOT_STATED
    return caller_ref.no_user_reason


class ServiceFastMCP(FastMCP):
    """FastMCP that refuses an argument a tool does not declare.

    FastMCP ignores unknown arguments. On a service runtime an ignored argument is one
    the allow-list never saw, so it is refused and named instead.

    It also publishes what this endpoint does when describe_schema's ``includeProperties``
    is left out, if that was configured to be ``false``: a model reads the default from
    the schema and the description. Not configured, the list is FastMCP's own, untouched.
    """

    def __init__(self, service_config: ServiceConfig, **settings: Any) -> None:
        """``settings`` are FastMCP's own."""
        super().__init__(**settings)
        self._service_config = service_config

    async def list_tools(self) -> list[PublishedTool]:
        """The tools; with ``includeProperties`` defaulting to ``false`` here, describe_schema says so."""
        tools = await super().list_tools()
        if self._service_config.default_include_properties:
            return tools
        return [
            _without_properties_by_default(tool) if tool.name == _INCLUDE_PROPERTIES_TOOL else tool for tool in tools
        ]

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Sequence[ContentBlock] | dict[str, Any]:
        """Refuse undeclared arguments, then call the tool."""
        declared = {tool.name: set((tool.inputSchema or {}).get("properties", {})) for tool in await self.list_tools()}
        if name in declared:
            unknown = sorted(str(key) for key in set(arguments or {}) - declared[name])
            if unknown:
                audit_service_call(
                    self._service_config,
                    name,
                    self.get_context(),
                    namespace=None,
                    outcome="refused",
                    reason="undeclared_argument",
                )
                raise ToolError(f"Unknown argument for {name}: {_clip(unknown[0])}")
        return await super().call_tool(name, arguments)


def _without_properties_by_default(tool: PublishedTool) -> PublishedTool:
    """A copy of describe_schema's entry that publishes ``includeProperties`` with default ``false``."""
    schema = {**tool.inputSchema, "properties": dict(tool.inputSchema.get("properties", {}))}
    declared = schema["properties"].get("includeProperties")
    if isinstance(declared, dict):
        schema["properties"]["includeProperties"] = {**declared, "default": False}
    description = tool.description
    if description is not None:
        description = description.replace(_INCLUDE_PROPERTIES_STOCK_TEXT, _INCLUDE_PROPERTIES_CONFIGURED_TEXT)
    return tool.model_copy(update={"inputSchema": schema, "description": description})


class ServiceTools:
    """The six service tools over the stock ones."""

    def __init__(
        self,
        config: ServiceConfig,
        stock: Mapping[str, StockTool],
        *,
        gate: CallGate | None = None,
        verifier: EndUserVerifier | None = None,
        may_view: MayView | None = None,
        names: NamespaceNames | None = None,
    ) -> None:
        """``stock`` maps each tool name to the stock tool; ``may_view`` and ``names`` serve the data domain list."""
        missing = [name for name in TOOL_NAMES if name not in stock]
        if missing:
            raise ValueError(f"stock tools missing: {missing}")
        self._config = config
        self._stock = stock
        self._may_view = may_view
        self._names = names or NamespaceNames(config)
        self._gate = gate or CallGate(config)
        self._verifier = verifier or EndUserVerifier(config)
        self._bound = ConcurrencyBound(config.max_concurrent)

    # ── the shared steps ────────────────────────────────────────────────────

    def _default_applied(self, requested: int | None) -> int | None:
        """The default result size, for the audit line, when the caller named none; else ``None``."""
        return default_limit(self._config, "maxResults", None) if requested is None else None

    async def _run(
        self,
        tool: str,
        ctx: Any,
        requested: str | None,
        options: Callable[[], dict[str, Any]],
        *,
        budget_ms: Callable[[dict[str, Any]], int] | None = None,
        default_max_results: int | None = None,
        default_include_properties: bool | None = None,
    ) -> str:
        started = time.perf_counter()
        # What the caller asked for, until the pin has said which namespace the call is for.
        namespace = requested
        identity: CallIdentity | None = None
        # The data domains to choose from, when the call is answered with them instead of data.
        choice: list[dict[str, str]] | None = None
        # Filled in by the Context Manager client while the stock tool runs (in a child task).
        notes: dict[str, int] = {}

        def audit(**fields: Any) -> None:
            audit_service_call(
                self._config,
                tool,
                ctx,
                namespace=namespace,
                started=started,
                default_max_results=default_max_results,
                default_include_properties=default_include_properties,
                identity=identity,
                cm_stream_retries=notes.get(STREAM_RETRIES_NOTE),
                namespace_requested=_requested_shown(requested) if namespace is None else None,
                **fields,
            )

        try:
            # The control item, read once for this call: is the endpoint serving, which
            # namespaces, under which limits. Then the pin, before any argument is looked at.
            control = await asyncio.to_thread(self._gate.control)
            # An endpoint that can list the user's data domains decides some calls after the token.
            namespace = (
                pinned_namespace(control, requested)
                if self._may_view is None
                else namespace_to_choose(control, requested)
            )
            arguments = options()
            wait_s = (budget_ms(arguments) if budget_ms else self._config.max_timeout_ms) / 1000 + _SERVE_WAIT_GRACE_S
            with self._bound:
                await asyncio.to_thread(self._gate.admit, control)
                # After the gate, so that verifying is metered like everything else; off the
                # event loop, because it may fetch the issuer's keys and ask the identity provider.
                # Refuses a call that names no user: nothing below runs as the service principal.
                identity = await asyncio.to_thread(
                    self._verifier.identify, request_meta(ctx), sealed_only=control.sealed_only
                )
                acting_as = current_call_identity.set(identity)
                noting = cm_call_notes.set(notes)
                try:
                    if namespace is None:
                        choice = await asyncio.wait_for(self._visible(control), timeout=_LIST_WAIT_S)
                    else:
                        result = await asyncio.wait_for(
                            self._stock[tool](ctx, namespaceId=namespace, **arguments), timeout=wait_s
                        )
                finally:
                    cm_call_notes.reset(noting)
                    current_call_identity.reset(acting_as)
        except ServiceRefusal as refusal:
            audit(outcome="refused", reason=refusal.reason)
            raise ValueError(str(refusal)) from None
        except TimeoutError:
            audit(outcome="error", reason="timeout")
            raise ValueError(f"The call took too long and was stopped. {TIMEOUT_HINT}") from None
        except GrantResolutionError as exc:
            # Only the choice raises it as it is (the stock tools pass it on as a cause).
            audit(outcome="error", reason=type(exc).__name__)
            raise ValueError(_grant_refusal_text(denied=False)) from exc
        except Exception as exc:
            # The stock tool has logged the detail; this line carries the kind only: a refusal
            # code when the error's type says "not allowed", else the type's name.
            refused = _refusal_reason(tool, exc)
            audit(
                outcome="error" if refused is None else "refused",
                reason=type(exc).__name__ if refused is None else refused,
            )
            if isinstance(exc.__cause__, GrantResolutionError) and identity is not None:
                # The resolver's own text names the principal's subject and the namespace id, and
                # for a failed lookup whatever the lower layer said. A tool error is read by the
                # calling agent's model and shown to its user, so they get a code and a sentence;
                # who and where are on this line and in the resolver's log.
                raise ValueError(_grant_refusal_text(denied=refused is not None)) from exc.__cause__
            raise
        if choice is not None:
            result = self._choice_answer(choice, requested, control)
            audit(outcome="ok", reason="namespace_choice", result_chars=len(result))
            return result
        audit(outcome="ok", result_chars=len(result))
        return result

    @staticmethod
    def _choice_answer(choice: list[dict[str, str]], requested: str | None, control: ServiceControl) -> str:
        """The answer of a call that read nothing: the data domains this user may view, and the one its value names."""
        answer: dict[str, Any] = {"namespaceRequired": True, "dataDomains": choice}
        hint = _CHOICE_HINT if choice else _CHOICE_EMPTY_HINT
        matched = _matched(requested, choice, control)
        if matched is not None:
            answer["matchedNamespaceId"], answer["matchedBy"] = matched
            hint = (
                _MATCHED_HINT.format(
                    by="display name" if matched[1] == "displayName" else "name", namespace_id=matched[0]
                )
                + hint
            )
        answer["hint"] = hint
        return json.dumps(answer, indent=2)

    # ── the list of data domains ────────────────────────────────────────────

    async def _visible(self, control: ServiceControl) -> list[dict[str, str]]:
        """The open namespaces the verified user of this call may view, each with its name.

        One question to the grant resolver per open namespace, for the user verified for
        this call. "No" leaves the namespace out; a question that cannot be answered
        fails the whole call - a list that silently lacks a namespace would read as "you
        have no access there". The name is the namespace's own record (``NamespaceNames``),
        else the one recorded at a console opening, else none.
        """
        if self._may_view is None:
            raise GrantResolutionError("the list of data domains is not available on this endpoint")
        visible: list[dict[str, str]] = []
        for namespace in control.namespaces:
            if await self._may_view(namespace):
                label = await asyncio.to_thread(self._names.label, namespace)
                visible.append({"namespaceId": namespace, **(label or control.labels.get(namespace, {}))})
        return visible

    async def list_data_domains(self, ctx: Context) -> str:
        """List the data domains (namespaces) the user of this call may query through this endpoint.

        Call this FIRST when you do not know which namespaceId to use, and whenever another
        tool answers that a namespace is not served. Each entry has the ``namespaceId`` to pass
        to the other tools and, where known, the data domain's ``name``, ``displayName`` and
        ``description``. The list holds only data domains that are open to agents AND that this
        user has been granted; it may be empty. Another tool called without a namespaceId, or with a
        data domain's name, answers this same list as ``namespaceRequired``, reading nothing.

        Args:
            ctx: MCP request context.

        Returns:
            JSON ``{dataDomains: [{namespaceId, name, displayName, description}], hint}``.
        """
        started = time.perf_counter()
        identity: CallIdentity | None = None

        def audit(**fields: Any) -> None:
            audit_service_call(
                self._config, LIST_TOOL, ctx, namespace=None, started=started, identity=identity, **fields
            )

        try:
            # The same order as every other tool: the control item (is the endpoint serving,
            # and what), the concurrency bound, the counters, then for whom the call is.
            control = await asyncio.to_thread(self._gate.control)
            with self._bound:
                await asyncio.to_thread(self._gate.admit, control)
                identity = await asyncio.to_thread(
                    self._verifier.identify, request_meta(ctx), sealed_only=control.sealed_only
                )
                acting_as = current_call_identity.set(identity)
                try:
                    visible = await asyncio.wait_for(self._visible(control), timeout=_LIST_WAIT_S)
                finally:
                    current_call_identity.reset(acting_as)
        except ServiceRefusal as refusal:
            audit(outcome="refused", reason=refusal.reason)
            raise ValueError(str(refusal)) from None
        except TimeoutError:
            audit(outcome="error", reason="timeout")
            raise ValueError("Listing the data domains took too long and was stopped; try again") from None
        except GrantResolutionError as exc:
            # Who and where are in the resolver's own log; the caller's model gets a sentence.
            audit(outcome="error", reason=type(exc).__name__)
            raise ValueError(_grant_refusal_text(denied=False)) from exc
        except Exception as exc:
            audit(outcome="error", reason=type(exc).__name__)
            raise
        result = json.dumps({"dataDomains": visible, "hint": _LIST_HINT if visible else _LIST_EMPTY_HINT}, indent=2)
        audit(outcome="ok", result_chars=len(result))
        return result

    # ── the tools ───────────────────────────────────────────────────────────

    async def list_metrics(
        self,
        ctx: Context,
        namespaceId: str | None = None,
        maxResults: OptionalInt = None,
        nextToken: str | None = None,
    ) -> str:
        """List governed metric definitions in the namespace.

        Returns metric summaries including name, description, dimensions, and synonyms.
        Use this tool FIRST to discover what metrics are available before querying.
        A metric's ``label`` is for display only; queries should use the metric ``name`` or its synonyms.

        Args:
            ctx: MCP request context.
            namespaceId: The ID of the data domain: the namespaceId that list_data_domains gives. Data is read
                only with an ID. Left out, or given a data domain's name, nothing is read: the answer lists the
                data domains this user may use (``namespaceRequired``) and the ID of the one a name matches.
            maxResults: Maximum number of metrics to return; limited on this endpoint.
            nextToken: Continuation token from a prior response.

        Returns:
            JSON with a ``metrics`` array; ``nextToken`` when there are more.
        """
        return await self._run(
            "list_metrics",
            ctx,
            namespaceId,
            lambda: {
                "maxResults": bounded_limit(self._config, "maxResults", maxResults),
                "nextToken": nextToken,
            },
        )

    async def describe_schema(
        self,
        ctx: Context,
        namespaceId: str | None = None,
        maxResults: OptionalInt = None,
        includeProperties: IncludeProperties = None,
        classFilter: str | None = None,
    ) -> str:
        """Describe available ontology classes, properties, and data source tables.

        Use this tool to understand what data is available and how entities are related
        before querying. Classes mapped to tables are listed first, then the rest by label.

        Args:
            ctx: MCP request context.
            namespaceId: The ID of the data domain: the namespaceId that list_data_domains gives. Data is read
                only with an ID. Left out, or given a data domain's name, nothing is read: the answer lists the
                data domains this user may use (``namespaceRequired``) and the ID of the one a name matches.
            maxResults: Maximum number of classes to return; limited on this endpoint. When omitted,
                a small default number of classes is returned, not the limit.
            includeProperties: Whether to include properties for each class (default True).
            classFilter: An exact class IRI, or an IRI namespace ending in # or /.

        Returns:
            JSON with ``classes`` array and ``ontologyVersion``.
        """
        # Left out (or null): what this endpoint is configured to do, which is True unless
        # the identity sets defaultIncludeProperties to false. The line says the endpoint chose.
        chosen = self._config.default_include_properties if includeProperties is None else None
        return await self._run(
            "describe_schema",
            ctx,
            namespaceId,
            lambda: {
                "maxResults": default_limit(self._config, "maxResults", maxResults),
                "includeProperties": includeProperties if chosen is None else chosen,
                "classFilter": classFilter,
            },
            default_max_results=self._default_applied(maxResults),
            default_include_properties=chosen,
        )

    async def query(
        self,
        ctx: Context,
        query: str,
        namespaceId: str | None = None,
        execute: bool | None = None,
        tierOverride: OptionalInt = None,
        mode: str | None = None,
        strategy: str | None = None,
        dimensions: list[dict] | None = None,
        includeSupporting: bool = True,
        includeDebugInfo: bool | None = None,
        maxResults: OptionalInt = None,
        timeoutMs: OptionalInt = None,
    ) -> str:
        """Answer a natural language question about the namespace's data.

        Resolves the question through governed metrics first, then ontology-guided SQL,
        then retrieval. This endpoint accepts a limited set of options; a value outside
        it is refused with an error naming the argument, never silently changed.

        Args:
            ctx: MCP request context.
            query: Natural-language question (e.g., "What is monthly revenue by region?").
            namespaceId: The ID of the data domain: the namespaceId that list_data_domains gives. Data is read
                only with an ID. Left out, or given a data domain's name, nothing is read: the answer lists the
                data domains this user may use (``namespaceRequired``) and the ID of the one a name matches.
            execute: Reserved; the query always runs.
            tierOverride: Not available on this endpoint unless the operator enabled it; omit.
            mode: Omit, or ``standard``.
            strategy: Omit, or ``nl_to_sql``.
            dimensions: Dimension filters, each a ``{name, value}`` object.
            includeSupporting: Whether to include supporting document chunks (default True).
            includeDebugInfo: Not available on this endpoint; omit or send ``false``.
            maxResults: Maximum result rows; limited on this endpoint.
            timeoutMs: Budget in milliseconds; limited on this endpoint.

        Returns:
            JSON envelope ``{result, requestId, sessionId}``.
        """

        def options() -> dict[str, Any]:
            checked = check_query_options(
                self._config,
                mode=mode,
                strategy=strategy,
                tier_override=tierOverride,
                include_debug_info=includeDebugInfo,
                max_results=maxResults,
                timeout_ms=timeoutMs,
            )
            return {
                "query": query,
                "execute": execute,
                "tierOverride": checked["tier_override"],
                "mode": checked["mode"],
                "strategy": checked["strategy"],
                "dimensions": dimensions,
                "includeSupporting": includeSupporting,
                "includeDebugInfo": checked["include_debug_info"],
                "maxResults": checked["max_results"],
                "timeoutMs": checked["timeout_ms"],
            }

        return await self._run("query", ctx, namespaceId, options, budget_ms=lambda arguments: arguments["timeoutMs"])

    async def translate_sparql(self, ctx: Context, query: str, namespaceId: str | None = None) -> str:
        """Translate a natural language query to SPARQL using the published ontology.

        Args:
            ctx: MCP request context.
            query: Natural-language question to translate.
            namespaceId: The ID of the data domain: the namespaceId that list_data_domains gives. Data is read
                only with an ID. Left out, or given a data domain's name, nothing is read: the answer lists the
                data domains this user may use (``namespaceRequired``) and the ID of the one a name matches.

        Returns:
            JSON ``{sparqlQuery, confidence, trace, ontologyVersion}``.
        """
        return await self._run("translate_sparql", ctx, namespaceId, lambda: {"query": query})

    async def rag_retrieval(
        self,
        ctx: Context,
        query: str,
        namespaceId: str | None = None,
        topK: OptionalInt = None,
        minScore: OptionalNumber = None,
        sourceFilter: list[str] | None = None,
        entityFilter: list[str] | None = None,
    ) -> str:
        """Retrieve semantically similar document chunks from the knowledge base.

        Args:
            ctx: MCP request context.
            query: Natural-language search query.
            namespaceId: The ID of the data domain: the namespaceId that list_data_domains gives. Data is read
                only with an ID. Left out, or given a data domain's name, nothing is read: the answer lists the
                data domains this user may use (``namespaceRequired``) and the ID of the one a name matches.
            topK: Maximum number of chunks to return (default 10); limited on this endpoint.
            minScore: Minimum similarity score threshold (0.0 to 1.0).
            sourceFilter: Not supported yet — leave unset.
            entityFilter: Not supported yet — leave unset.

        Returns:
            JSON ``{chunks, trace, queryEmbeddingModel}``.
        """
        return await self._run(
            "rag_retrieval",
            ctx,
            namespaceId,
            lambda: {
                "query": query,
                "topK": min(_RAG_DEFAULT_TOP_K, self._config.max_results)
                if topK is None
                else bounded_limit(self._config, "topK", topK),
                "minScore": minScore,
                "sourceFilter": sourceFilter,
                "entityFilter": entityFilter,
            },
        )

    async def graph_traversal(
        self,
        ctx: Context,
        startUri: str,
        namespaceId: str | None = None,
        maxDepth: int = 2,
        direction: str = "both",
        maxResults: OptionalInt = None,
        relationshipFilter: list[str] | None = None,
    ) -> str:
        """Traverse the semantic graph for entity relationships and context.

        Args:
            ctx: MCP request context.
            startUri: IRI of the entity to start traversal from.
            namespaceId: The ID of the data domain: the namespaceId that list_data_domains gives. Data is read
                only with an ID. Left out, or given a data domain's name, nothing is read: the answer lists the
                data domains this user may use (``namespaceRequired``) and the ID of the one a name matches.
            maxDepth: Maximum traversal depth (default 2, max 5).
            direction: ``outgoing``, ``incoming``, or ``both`` (default).
            maxResults: Maximum entities to return; limited on this endpoint. When omitted, a small
                default number of entities is returned, not the limit.
            relationshipFilter: Restrict traversal to these relationship (predicate) IRIs.

        Returns:
            JSON ``{entities, relationships, trace}``.
        """
        return await self._run(
            "graph_traversal",
            ctx,
            namespaceId,
            lambda: {
                "startUri": startUri,
                "maxDepth": maxDepth,
                "direction": direction,
                "maxResults": default_limit(self._config, "maxResults", maxResults),
                "relationshipFilter": relationshipFilter,
            },
            default_max_results=self._default_applied(maxResults),
        )


def register_service_tools(
    mcp: FastMCP,
    config: ServiceConfig,
    *,
    stock: Mapping[str, StockTool],
    gate: CallGate | None = None,
    verifier: EndUserVerifier | None = None,
    may_view: MayView | None = None,
    names: NamespaceNames | None = None,
) -> ServiceTools:
    """Replace the six stock tools on ``mcp`` with their service versions, and add the list of data domains.

    A deployed endpoint passes ``may_view`` (``server.py``): only then does a call read data only when it
    carries a pinned namespace ID. Without it a call that names nothing reads the one pinned namespace, as
    before 1.0.11; that is for tests and local stand-ins, never for an endpoint a gateway reaches.
    """
    tools = ServiceTools(config, stock, gate=gate, verifier=verifier, may_view=may_view, names=names)
    for name in TOOL_NAMES:
        mcp.remove_tool(name)
        mcp.add_tool(getattr(tools, name), name=name, annotations=READ_ONLY)
    mcp.add_tool(tools.list_data_domains, name=LIST_TOOL, annotations=READ_ONLY)
    return tools
