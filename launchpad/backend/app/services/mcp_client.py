"""Minimal MCP (streamable-HTTP) client for the shared gateway.

The gateway's inbound auth is AWS_IAM (SigV4): every call is signed with the
hub's own credentials via ``WorkspaceContext.credentials()`` — the same seam
``services/agentcore/gateway.py``'s wait helpers and the generated-code transport
(``templates/sigv4_gateway_transport.py.tmpl``) use, just invoked from the
console process instead of inside a Runtime container. JSON-RPC over a single
POST per call — enough for tools/list and tools/call from the console.
"""

import itertools
import json
import re
from typing import Any

import httpx
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

from app.core.errors import AppError
from app.core.secret_mask import clip
from app.services.workspace import WorkspaceContext

_rpc_id = itertools.count(1)


def _gateway_url(workspace: WorkspaceContext) -> str:
    url = workspace.resources.get("gateway_url")
    if not url:
        raise AppError(
            "gateway.not_bootstrapped",
            "gateway_url missing from this workspace's resource map — run its bootstrap",
            status_code=503,
        )
    return str(url)


def _signed_headers(
    workspace: WorkspaceContext, body: bytes, extra: dict[str, str]
) -> dict[str, str]:
    """SigV4-sign (service ``bedrock-agentcore``) a POST of ``body`` to the gateway."""
    aws_request = AWSRequest(method="POST", url=_gateway_url(workspace), data=body, headers=extra)
    SigV4Auth(workspace.credentials(), "bedrock-agentcore", workspace.region).add_auth(aws_request)
    return dict(aws_request.headers)


# contract I2: the governed Gateway methods that carry the principal token
_PRINCIPAL_METHODS = ("tools/list", "tools/call")
_PRINCIPAL_META_KEY = "launchpad/principal"


def _rpc(
    workspace: WorkspaceContext, method: str, params: dict | None = None, *, timeout: float = 60,
    principal: Any | None = None,
) -> dict:
    gateway_url = _gateway_url(workspace)
    params = dict(params or {})
    delegation = None
    if method == "tools/call":
        from app.services import coa_delegation

        # a console user trying a COA tool calls it as themselves (`agentId: "hub"`,
        # docs/cn/interfaces/coa-delegation.md): the person's token is sealed into the hub's
        # principal token below, for the gateway's interceptor, and nothing is put into
        # `_meta` here (amendment 18). On a gateway without its interceptor `_meta` gets the
        # caller reference with its reason — never a token. Every other tool gets nothing
        delegation = coa_delegation.for_hub_call(str(params.get("name") or ""), principal,
                                                 workspace=workspace)
        if delegation is not None and delegation.meta():
            params["_meta"] = {**(params.get("_meta") or {}), **delegation.meta()}
    if method in _PRINCIPAL_METHODS:
        from app.services import principal_mint

        token = principal_mint.mint_for_hub_call(
            workspace.id, principal, gateway_id=str(workspace.resources.get("gateway_id") or ""),
            delegation=delegation)
        if token:  # the interceptor on for this workspace: who asked, in params._meta
            params["_meta"] = {**(params.get("_meta") or {}), _PRINCIPAL_META_KEY: token}
    payload = {"jsonrpc": "2.0", "id": next(_rpc_id), "method": method, "params": params}
    body = json.dumps(payload).encode("utf-8")
    headers = _signed_headers(
        workspace,
        body,
        {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
    )
    response = httpx.post(gateway_url, content=body, headers=headers, timeout=timeout)
    if response.status_code in (401, 403):
        raise AppError(
            "gateway.unauthorized",
            f"gateway rejected the call ({response.status_code})",
            {"body": clip(response.text, 300)},
            status_code=response.status_code,
        )
    response.raise_for_status()
    result = _parse_jsonrpc_body(response)
    if "error" in result:
        if method == "tools/call":
            refused = data_identity_error(str(params.get("name") or ""), result["error"])
            if refused is not None:
                raise refused
        raise AppError("gateway.rpc_error", str(result["error"].get("message")), result["error"])
    return result.get("result", {})


# A data tool the gateway did not send on because the call carries no person's identity
# (the interceptor's `coa_identity_required`; `policy-principal-contracts.md`, amendment 17):
# the built-in administrator, the identity provider out of reach, a token that could not be
# sealed.
CODE_DATA_IDENTITY_REQUIRED = "gateway.data_identity_required"
# the reasons that pass on their own: the same call may be answered a few minutes later
_PASSING_REASONS = frozenset({"token_unavailable", "seal_unavailable", "sealed_token_unreadable"})
_DECISION_ID = re.compile(r"[0-9a-f]{32}")  # `policy.contracts.codec.decision_id`


def data_identity_error(tool: str, error: Any) -> AppError | None:
    """The answer to somebody who tried a data tool and was refused for want of a person's
    identity — or None when ``error`` (the gateway's JSON-RPC error) is anything else, which
    stays ``gateway.rpc_error``. The interceptor names its reason by one word; the answer
    carries that word (``detail.reason``: the console has a sentence for it in its own
    language, the Chat page's — ``v2.chat.dataIdentity.reason.<word>``) and, as its message,
    the text a conversation's tool result shows for the same refusal, rebuilt from the word
    with the interceptor's own sentences — nothing the gateway sent is repeated. 503 for a
    reason that passes on its own, 403 for one that asking again does not change."""
    from app.policy.interceptor.core import COA_IDENTITY_REQUIRED, COA_REASON_SENTENCES
    from app.services import policy_denials

    if not isinstance(error, dict):
        return None
    reason = policy_denials.data_identity_refusal(error.get("message"))
    if reason is None:
        return None
    detail: dict[str, Any] = {"reason": reason, "tool": tool}
    decision = (error.get("data") or {}).get("decision_id") if isinstance(
        error.get("data"), dict) else None
    if isinstance(decision, str) and _DECISION_ID.fullmatch(decision):
        detail["decision_id"] = decision  # the gateway's decision line, for an operator
    return AppError(
        CODE_DATA_IDENTITY_REQUIRED,
        f"{COA_IDENTITY_REQUIRED}: no data was read (reason: {reason}). "
        f"{COA_REASON_SENTENCES[reason]}",
        detail, status_code=503 if reason in _PASSING_REASONS else 403)


def _parse_jsonrpc_body(response: httpx.Response) -> dict:
    text = response.text
    if response.headers.get("content-type", "").startswith("text/event-stream"):
        for line in text.splitlines():
            if line.startswith("data:"):
                return json.loads(line[5:].strip())
        raise AppError("gateway.bad_response", "no data frame in SSE response")
    return json.loads(text) if text.strip() else {}


def tools_list(workspace: WorkspaceContext, principal: Any | None = None, *,
               timeout: float = 60) -> list[dict[str, Any]]:
    """``principal``: the console user the list is for; none = the hub."""
    result = _rpc(workspace, "tools/list", principal=principal, timeout=timeout)
    tools = result.get("tools") if isinstance(result, dict) else None
    if not isinstance(tools, list) or any(
        not isinstance(tool, dict) or not isinstance(tool.get("name"), str) or not tool["name"]
        for tool in tools
    ):
        raise AppError("gateway.bad_response", "tools/list returned an invalid tools collection")
    return tools


def tools_call(workspace: WorkspaceContext, name: str, arguments: dict[str, Any],
               principal: Any | None = None) -> dict[str, Any]:
    return _rpc(workspace, "tools/call", {"name": name, "arguments": arguments},
                principal=principal)
