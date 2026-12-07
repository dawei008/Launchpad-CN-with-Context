"""Tool catalog (gateway MCP tools + builtins) and builtin-tool demos."""

import threading
import time
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from app.core.errors import AppError, reported_error
from app.core.secret_mask import clip
from app.deployer.pipeline import method_capabilities, registered_methods
from app.routers.workspaces import WorkspaceScope, require_workspace
from app.services import aws_clients, mcp_client
from app.services.agentcore import browser_stream
from app.services.agentcore.client import control_client
from app.services.public_fetch import is_public_address
from app.services.workspace import WorkspaceContext

router = APIRouter(prefix="/api", tags=["tools"])

BUILTIN_TOOLS = [
    {
        "name": "code-interpreter",
        "source": "builtin",
        "description": "AgentCore managed sandbox that executes code (aws.codeinterpreter.v1).",
        "inputSchema": {
            "type": "object",
            "properties": {"code": {"type": "string", "description": "Code to execute"}},
            "required": ["code"],
        },
        "auth": "IAM",
    },
    {
        "name": "browser",
        "source": "builtin",
        "description": "AgentCore managed cloud browser for web automation (aws.browser.v1).",
        "inputSchema": {
            "type": "object",
            "properties": {"url": {"type": "string", "description": "Page to open"}},
            "required": ["url"],
        },
        "auth": "IAM",
    },
]


def builtin_methods(name: str) -> list[str]:
    """The deploy methods whose declared domain renders builtin ``name`` (read
    off ``MethodCapabilities.builtin_tools``; the V2 wizard offers a builtin only
    where it renders — elsewhere `POST /api/agents` answers 422 `agent.method_unsupported`)."""
    return [m for m in registered_methods() if name in method_capabilities(m).builtin_tools]


for _row in BUILTIN_TOOLS:
    _row["methods"] = builtin_methods(_row["name"])

# Per workspace: the gateway tool catalog belongs to one environment's gateway.
_cache: dict[str, dict[str, Any]] = {}

BROWSER_DEMO_SESSION_SECONDS = 300
BROWSER_DEMO_VIEWPORT = {"width": 1280, "height": 720}
BROWSER_DEMO_DEFAULT_IDENTIFIER = "aws.browser.v1"
_browser_demo_lock = threading.Lock()
_browser_demo_timers: dict[str, threading.Timer] = {}


@dataclass(slots=True)
class _BrowserDemoSession:
    client: Any
    browser_identifier: str
    profile_identifier: str | None
    save_profile: bool
    # The environment that started it: the browser lives in that account/region,
    # so only that workspace may stop it (the dict itself is process-global).
    workspace_id: str


_browser_demo_sessions: dict[str, _BrowserDemoSession] = {}


def _console_principal(request: Request) -> Any:
    """Who asks — the governed Gateway sees the console user (I2)."""
    from app.routers.auth import require_identity
    from app.services.policy_entities import Principal

    return Principal.from_identity(require_identity(request))


def _principal_kwargs(principal: Any) -> dict[str, Any]:
    """``{"principal": …}`` only while the interceptor switch may be on — off, the client is
    called without one."""
    from app.core.config import get_settings

    return {"principal": principal} if get_settings().policy_gateway_interceptor else {}


def _cache_key(workspace_id: str, principal: Any) -> str:
    """The workspace alone while the interceptor switch is off; per principal
    once it may be on — the Gateway then answers tools/list per user."""
    from app.core.config import get_settings

    if not get_settings().policy_gateway_interceptor:
        return workspace_id
    return f"{workspace_id}|{principal.kind}:{principal.id}"


def _gateway_name(resources: dict[str, Any]) -> str | None:
    """The name of the workspace's gateway: AgentCore's gateway id is the name it was
    created with plus a generated suffix (`launchpad-gw-<env>-<10 characters>`). None while
    the workspace has no gateway."""
    gateway_id = str(resources.get("gateway_id") or "")
    if not gateway_id:
        return None
    name, _, suffix = gateway_id.rpartition("-")
    return name if name and len(suffix) == 10 else gateway_id


@router.get("/tools")
def list_tools(
    request: Request,
    refresh: bool = False,
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    principal = _console_principal(request)
    # with the interceptor on, the Gateway filters tools/list per user: never share one
    # user's list with another through the cache
    key = _cache_key(ws.id, principal)
    slot = _cache.setdefault(key, {"tools": None, "at": 0.0})
    gateway_name = _gateway_name(ws.context.resources)
    gateway_tools: list[dict[str, Any]] = []
    gateway_error: str | None = None
    if not refresh and slot["tools"] is not None and time.time() - slot["at"] < 60:
        gateway_tools = slot["tools"]
    else:
        try:
            raw = mcp_client.tools_list(ws.context, **_principal_kwargs(principal))
            gateway_tools = [
                {
                    "name": t["name"],
                    "source": "gateway",
                    "target": t["name"].split("___")[0] if "___" in t["name"] else "",
                    "description": t.get("description", ""),
                    "inputSchema": t.get("inputSchema", {}),
                    "auth": f"IAM · via {gateway_name or 'gateway'}",
                }
                for t in raw
            ]
            slot["tools"], slot["at"] = gateway_tools, time.time()
        except AppError as exc:
            gateway_error = exc.code
    return {
        "gateway_url": ws.context.resources.get("gateway_url"),
        # the gateway the tools were read from, by the name this environment gave it
        "gateway_name": gateway_name,
        "gateway_error": gateway_error,
        "tools": gateway_tools + BUILTIN_TOOLS,
    }


class ToolCallRequest(BaseModel):
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


@router.post("/tools/call")
def call_tool(
    req: ToolCallRequest,
    request: Request,
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    from app.services import coa_delegation

    principal = _console_principal(request)
    # a COA tool is always called as the console user who tries it (coa-delegation.md); the
    # other tools name the principal only while the interceptor switch may be on
    kwargs = ({"principal": principal} if coa_delegation.is_coa_tool(req.name)
              else _principal_kwargs(principal))
    return mcp_client.tools_call(ws.context, req.name, req.arguments, **kwargs)


class CodeDemoRequest(BaseModel):
    code: str = Field(
        default="import math\nprint('sqrt(1764) =', math.isqrt(1764))",
        max_length=4000,
    )


@router.post("/demos/code-interpreter")
def demo_code_interpreter(
    req: CodeDemoRequest,
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    from bedrock_agentcore.tools import CodeInterpreter

    # `session=` is what keeps this in the workspace's account: the SDK builds its
    # own control/data-plane clients, and without a session it builds them off
    # ambient credentials — a spoke workspace's demo would then run in the hub.
    interpreter = CodeInterpreter(
        region=ws.context.region, session=ws.context.sdk_session()
    )
    started = time.monotonic()
    try:
        interpreter.start(session_timeout_seconds=300)
        response = interpreter.invoke("executeCode", {"language": "python", "code": req.code})
        chunks: list[str] = []
        for event in response.get("stream", []):
            result = event.get("result", {})
            for item in result.get("content", []):
                if item.get("type") == "text":
                    chunks.append(item.get("text", ""))
        return {
            "stdout": "\n".join(chunks),
            "session_id": interpreter.session_id,
            "latency_ms": int((time.monotonic() - started) * 1000),
        }
    finally:
        try:
            interpreter.stop()
        except Exception:
            pass


class BrowserDemoRequest(BaseModel):
    url: str = Field(default="https://example.com", max_length=2000)
    web_bot_auth: bool = False
    browser_identifier: str | None = Field(
        default=None,
        max_length=128,
        pattern=r"^[A-Za-z0-9._-]+$",
    )
    profile_identifier: str | None = Field(
        default=None,
        max_length=128,
        pattern=r"^[A-Za-z0-9_-]+$",
    )
    save_profile: bool = False


_BLOCKED_HOSTS = ("localhost", "metadata.google.internal")


def _validate_demo_url(url: str) -> None:
    """The demo browser runs in AgentCore's cloud sandbox (not our VPC), but
    still refuse non-web schemes and internal/metadata targets — resolve the
    host and judge the ACTUAL IPs so decimal/hex/octal/IPv6 encodings and DNS
    names for private ranges can't slip through (defense in depth)."""
    import ipaddress
    import socket
    from urllib.parse import urlparse

    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    blocked = (
        parsed.scheme not in ("http", "https")
        or not host
        or host in _BLOCKED_HOSTS
        or host.endswith(".internal")
    )
    if not blocked:
        try:
            infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
            addresses = [ipaddress.ip_address(info[4][0]) for info in infos]
        except (OSError, ValueError):
            addresses = []  # unresolvable — let the sandbox browser fail it
        blocked = any(not is_public_address(ip) for ip in addresses)
    if blocked:
        raise AppError("tools.url_blocked", f"url not allowed for the browser demo: {url}")


def _list_control_resources(
    workspace: WorkspaceContext, operation: str, result_key: str
) -> list[dict[str, Any]]:
    client = control_client(workspace)
    paginator = client.get_paginator(operation)
    return [
        item
        for page in paginator.paginate()
        for item in page.get(result_key, [])
    ]


def _is_admin(request: Request) -> bool:
    from app.routers.auth import require_identity

    return require_identity(request).is_admin


@router.get("/demos/browser/options")
def browser_demo_options(
    request: Request,
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """The custom browsers and browser profiles a demo may run on. They are the ACCOUNT's:
    the platform creates none and records none as its own, so one of another environment
    cannot be told from one of this — they are listed for an administrator only. A member
    is offered none (the demo runs on the default browser without a profile) and the
    account is not listed for them."""
    if not _is_admin(request):
        return {"browsers": [], "profiles": []}
    try:
        custom_browsers = []
        client = control_client(ws.context)
        for summary in _list_control_resources(
            ws.context, "list_browsers", "browserSummaries"
        ):
            detail = client.get_browser(browserId=summary["browserId"])
            custom_browsers.append(
                {
                    "identifier": summary["browserId"],
                    "name": summary.get("name") or summary["browserId"],
                    "description": summary.get("description", ""),
                    "status": detail.get("status", summary.get("status", "UNKNOWN")),
                    "web_bot_auth": bool(
                        detail.get("browserSigning", {}).get("enabled")
                    ),
                }
            )
        profiles = [
            {
                "identifier": summary["profileId"],
                "name": summary.get("name") or summary["profileId"],
                "description": summary.get("description", ""),
                "status": summary.get("status", "UNKNOWN"),
                "last_saved_at": (
                    summary["lastSavedAt"].isoformat()
                    if hasattr(summary.get("lastSavedAt"), "isoformat")
                    else summary.get("lastSavedAt")
                ),
                "last_saved_browser_identifier": summary.get("lastSavedBrowserId"),
            }
            for summary in _list_control_resources(
                ws.context,
                "list_browser_profiles",
                "profileSummaries",
            )
        ]
    except Exception as exc:
        raise AppError(
            "tools.browser_options_failed",
            "failed to list browser demo resources",
            status_code=502,
        ) from exc
    return {
        "browsers": sorted(custom_browsers, key=lambda item: item["name"].lower()),
        "profiles": sorted(profiles, key=lambda item: item["name"].lower()),
    }


# Web Bot Auth request signing does not exist in
# the China partition — `CreateBrowser` with `browserSigning.enabled=true` answers
# ValidationException "Browser signing configuration is not enabled in this environment"
# in both cn-northwest-1 and cn-north-1, so no signed browser can ever be READY there.
# One partition-derived answer drives `GET /api/capabilities.tools.browser_signing` (the
# console hides the Web Bot Auth toggle) and the 409 below (a client that still asks).
_BROWSER_SIGNING_UNSUPPORTED_PARTITIONS = frozenset({"aws-cn"})


def browser_signing_supported(workspace: WorkspaceContext) -> bool:
    """Whether the workspace's partition offers Web Bot Auth browser signing."""
    return workspace.partition not in _BROWSER_SIGNING_UNSUPPORTED_PARTITIONS


def _assert_browser_demo_available(workspace: WorkspaceContext) -> None:
    """Refuse the browser demo in a cross-account workspace.

    `BrowserClient` takes a region and nothing else: it builds its boto3 clients
    off ambient credentials with no way to pass a session (unlike
    `CodeInterpreter`, which accepts one). In a spoke workspace it would start a
    browser session in the HUB account while the console said otherwise, so this
    fails loudly instead. `tests/test_client_funnel.py` asserts the SDK still has
    no `session` parameter — the day it grows one, that test fails and this gate
    comes out.
    """
    if workspace.role_arn is None:
        return
    raise AppError(
        "workspace.cross_account_tool_unavailable",
        "the browser demo can only run under the hub's own credentials, so it "
        "cannot target a workspace reached through an assumed role",
        {"workspace_id": workspace.id},
        status_code=409,
    )


def _resolve_browser_demo_configuration(
    req: BrowserDemoRequest,
    workspace: WorkspaceContext,
) -> tuple[str, str | None]:
    if req.save_profile and not req.profile_identifier:
        raise AppError(
            "tools.browser_profile_required",
            "select a browser profile before enabling profile save",
            status_code=422,
        )

    if req.web_bot_auth and not browser_signing_supported(workspace):
        raise AppError(
            "browser.signing_unsupported_in_partition",
            "Web Bot Auth browser signing is not available in this partition",
            {"partition": workspace.partition},
            status_code=409,
        )

    browser_identifier = BROWSER_DEMO_DEFAULT_IDENTIFIER
    try:
        client = control_client(workspace)
        if req.web_bot_auth:
            if not req.browser_identifier:
                raise AppError(
                    "tools.browser_required",
                    "select a Web Bot Auth browser",
                    status_code=422,
                )
            browser = client.get_browser(browserId=req.browser_identifier)
            if (
                browser.get("status") != "READY"
                or not browser.get("browserSigning", {}).get("enabled")
            ):
                raise AppError(
                    "tools.browser_web_bot_auth_unavailable",
                    "the selected browser is not READY with Web Bot Auth enabled",
                    status_code=422,
                )
            browser_identifier = req.browser_identifier

        if req.profile_identifier:
            profile = client.get_browser_profile(profileId=req.profile_identifier)
            if profile.get("status") != "READY":
                raise AppError(
                    "tools.browser_profile_unavailable",
                    "the selected browser profile is not READY",
                    status_code=422,
                )
    except AppError:
        raise
    except Exception as exc:
        raise AppError(
            "tools.browser_configuration_failed",
            "failed to validate browser demo resources",
            status_code=502,
        ) from exc
    return browser_identifier, req.profile_identifier


def _stop_browser_demo_session(
    session_id: str, workspace_id: str | None = None
) -> dict[str, bool | None]:
    """Stop and forget one demo session.

    `workspace_id` is the caller's environment; `None` is the expiry timer, which
    owns every session. A session another workspace started is left running and
    answers exactly like an expired one — the console stops a possibly-expired
    previous session before starting the next, so "already gone" has to remain a
    success, and a 404 here would be the one place a foreign id is
    distinguishable from a missing one.
    """
    with _browser_demo_lock:
        session = _browser_demo_sessions.get(session_id)
        if session is not None and workspace_id not in (None, session.workspace_id):
            return {"stopped": False, "profile_saved": None}
        _browser_demo_sessions.pop(session_id, None)
        timer = _browser_demo_timers.pop(session_id, None)
    if timer is not None and timer is not threading.current_thread():
        timer.cancel()
    if session is None:
        return {"stopped": False, "profile_saved": None}

    profile_saved: bool | None = None
    if session.save_profile and session.profile_identifier:
        try:
            session.client.data_plane_client.save_browser_session_profile(
                browserIdentifier=session.browser_identifier,
                sessionId=session_id,
                profileIdentifier=session.profile_identifier,
            )
            profile_saved = True
        except Exception:
            profile_saved = False
    session.client.stop()
    return {"stopped": True, "profile_saved": profile_saved}


def _expire_browser_demo_session(session_id: str) -> None:
    try:
        _stop_browser_demo_session(session_id)
    except Exception:
        pass


def _retain_browser_demo_session(
    client: Any,
    *,
    browser_identifier: str,
    profile_identifier: str | None,
    save_profile: bool,
    workspace_id: str,
) -> None:
    session_id = client.session_id
    if not session_id:
        raise RuntimeError("browser session did not return an id")
    timer = threading.Timer(
        BROWSER_DEMO_SESSION_SECONDS,
        _expire_browser_demo_session,
        args=(session_id,),
    )
    timer.daemon = True
    with _browser_demo_lock:
        _browser_demo_sessions[session_id] = _BrowserDemoSession(
            client=client,
            browser_identifier=browser_identifier,
            profile_identifier=profile_identifier,
            save_profile=save_profile,
            workspace_id=workspace_id,
        )
        _browser_demo_timers[session_id] = timer
    timer.start()


@router.post("/demos/browser")
def demo_browser(
    req: BrowserDemoRequest,
    request: Request,
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    if (req.browser_identifier or req.profile_identifier) and not _is_admin(request):
        # a custom browser or a profile is a resource of the account nobody recorded as
        # this environment's (`browser_demo_options`): running on one — and saving the
        # session into a profile — is an administrator's, whoever learnt its id
        raise AppError(
            "tools.browser_resource_admin_only",
            "only an administrator can run the browser demo on a custom browser or a "
            "browser profile — leave both empty to use the default browser",
            status_code=403,
        )
    _assert_browser_demo_available(ws.context)

    from bedrock_agentcore.tools import BrowserClient
    from playwright.sync_api import sync_playwright

    _validate_demo_url(req.url)
    browser_identifier, profile_identifier = _resolve_browser_demo_configuration(
        req, ws.context
    )
    credentials = _demo_signing_credentials(ws.context)
    client = BrowserClient(region=ws.context.region)
    started = time.monotonic()
    retained = False
    try:
        start_kwargs: dict[str, Any] = {
            "identifier": browser_identifier,
            "session_timeout_seconds": BROWSER_DEMO_SESSION_SECONDS,
            "viewport": BROWSER_DEMO_VIEWPORT,
        }
        if profile_identifier:
            start_kwargs["profile_configuration"] = {
                "profileIdentifier": profile_identifier
            }
        client.start(**start_kwargs)
        # SDK 1.17.0 `generate_ws_headers` / `generate_live_view_url` build a
        # Global-only host (ENOTFOUND in aws-cn); both URLs are signed here from the
        # client's resolved data-plane endpoint instead (shared recipe with the Harness
        # builtin — services/agentcore/browser_stream.py).
        ws_url, headers = browser_stream.stream_endpoint(client, credentials)
        with sync_playwright() as pw:
            browser = pw.chromium.connect_over_cdp(ws_url, headers=headers)
            context = browser.contexts[0] if browser.contexts else browser.new_context()
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(req.url, wait_until="domcontentloaded", timeout=30000)
            title = page.title()
            # Exiting Playwright disconnects automation while the AgentCore session
            # remains alive for the DCV Live View client.
        live_view_url = browser_stream.live_view_url(
            client, credentials, expires=BROWSER_DEMO_SESSION_SECONDS
        )
        _retain_browser_demo_session(
            client,
            browser_identifier=browser_identifier,
            profile_identifier=profile_identifier,
            save_profile=req.save_profile,
            workspace_id=ws.id,
        )
        retained = True
        return {
            "url": req.url,
            "title": title,
            "session_id": client.session_id,
            "latency_ms": int((time.monotonic() - started) * 1000),
            "live_view_url": live_view_url,
            "live_view_expires_in": BROWSER_DEMO_SESSION_SECONDS,
            "viewport": BROWSER_DEMO_VIEWPORT,
            "browser_identifier": browser_identifier,
            "web_bot_auth": req.web_bot_auth,
            "profile_identifier": profile_identifier,
            "save_profile": req.save_profile,
        }
    except AppError:
        raise
    except Exception as exc:
        # a failing session start / stream dial / navigation is one bounded
        # envelope, not a plain-text 500 (the session is stopped below)
        raise AppError(
            "demo.browser_failed",
            "the browser demo failed",
            {"reason": _demo_failure_reason(exc)},
            status_code=502,
        ) from exc
    finally:
        if not retained:
            try:
                client.stop()
            except Exception:
                pass


def _demo_signing_credentials(workspace: WorkspaceContext) -> Any:
    """The credentials the demo signs the session's stream / live-view URLs with: the
    workspace's own session from the one client funnel. The demo only runs under the
    hub's credentials (`_assert_browser_demo_available`), so these are the credentials the
    SDK's `BrowserClient` resolved for its own clients as well."""
    return aws_clients.get_session(
        workspace.account_id, workspace.region, workspace.role_arn, workspace.external_id
    ).get_credentials()


DEMO_FAILURE_REASON_CHARS = 300


def _demo_failure_reason(exc: BaseException) -> str:
    """One bounded line — never a traceback, never more than `DEMO_FAILURE_REASON_CHARS`
    characters, and never what an AWS call said (`reported_error` — the type
    with the error code and operation for an AWS answer, the type alone for a transport
    failure, `Type: message` for the browser's own errors; the text goes to the log)."""
    return clip(reported_error(exc, "browser demo failed"), DEMO_FAILURE_REASON_CHARS)


@router.delete("/demos/browser/{session_id}")
def stop_demo_browser(
    session_id: str,
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    try:
        result = _stop_browser_demo_session(session_id, ws.id)
    except Exception as exc:
        raise AppError(
            "tools.browser_stop_failed",
            "failed to stop the browser demo session",
            status_code=502,
        ) from exc
    return {"session_id": session_id, **result}
