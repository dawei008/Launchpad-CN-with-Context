# <launchpad-principal-carrier:v1>  # --- CN per-user principal ---
# The hub mints a short-lived principal token per turn (who the agent acts for) and sends it
# as payload["launchpad"]["principal"]. This block keeps it for the turn and puts it into
# params._meta["launchpad/principal"] of every Gateway MCP tools/call and tools/list the
# SigV4 transport sends (contract I2), plus Global's policy-session header. The token is a
# bearer credential: it is never logged, never shown to the model, never put into memory.
# One AgentCore Runtime session runs in its own microVM and the MCP client signs requests on
# its own background thread, so the token is held per process (not in a context variable) —
# and only for the TURN: set when the turn starts, cleared when it ends (a `finally`), so a
# later turn never inherits it; a turn without a token clears the previous one at its start.
#
# COA delegation (docs/cn/interfaces/coa-delegation.md): a turn started by a
# signed-in console user may also carry payload["launchpad"]["coa"] = {"tools": "<target>___",
# "gateway": "<gateway url>", "caller": {...}, "token": "<the user's access token>"}. It is
# TAKEN OUT of the payload when the turn starts (nothing downstream ever sees it), kept and
# cleared with the principal token, and put into params._meta["coa/caller-ref"] /
# ["coa/user-token"] of exactly the tools/call requests that name a tool of that target and
# go to that Gateway URL — never tools/list, never another target, never another server.
# A turn may outlive its 15-minute credentials. The hub then invokes the SAME runtime session
# with payload["launchpad"]["renew"] = {"turn": "<the turn's id>", "principal": "<a fresh
# principal token>", "coa": "<a fresh user token>"} (either or both) — the id being the one
# the turn's own request carried as payload["launchpad"]["turn"]. That invocation is not a
# turn: it swaps the credentials of the running turn it names (and of no other), answers
# {"launchpad_renewed": true|false} and ends.
#
# BYOC: this file ships verbatim as samples/byoc/launchpad_policy_principal.py. Run every
# invocation inside `with launchpad_principal_scope(payload):` (or wrap an async-generator
# entrypoint's events in `launchpad_principal_turn(payload, events)`), then either pass the
# outgoing JSON-RPC body of each Gateway call through `launchpad_principal_body(body)` before
# signing it, or — with an httpx-based SigV4 auth flow — sign `_launchpad_with_principal(request)`.
import base64 as _lp_principal_b64
import contextlib as _lp_principal_contextlib
import json as _lp_principal_json
import threading as _lp_principal_threading

LAUNCHPAD_PRINCIPAL_META_KEY = "launchpad/principal"
LAUNCHPAD_POLICY_SESSION_HEADER = "x-amzn-bedrock-agentcore-policy-session-id"
LAUNCHPAD_COA_TOKEN_META_KEY = "coa/user-token"
LAUNCHPAD_COA_CALLER_META_KEY = "coa/caller-ref"
_LAUNCHPAD_PRINCIPAL_METHODS = ("tools/call", "tools/list")
_launchpad_principal_lock = _lp_principal_threading.Lock()
# token / psid / coa: what the running turn carries now; origin: the token it STARTED with
# (how the turn's end recognises itself after a renewal); turn: the id its renewals name
_launchpad_principal_state = {"token": None, "psid": None, "coa": None, "origin": None,
                              "turn": None}


def _launchpad_principal_psid(token):
    """The token's psid claim (read without trust — the Gateway interceptor verifies)."""
    try:
        segment = token.split(".")[1]
        claims = _lp_principal_json.loads(
            _lp_principal_b64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))
        psid = claims.get("psid") if isinstance(claims, dict) else None
        return psid if isinstance(psid, str) else None
    except Exception:
        return None


def _launchpad_coa_take(payload):
    """The turn's COA delegation, REMOVED from the request payload (the entrypoint, the
    memory hooks and anything that logs or traces the payload never see the user's token):
    ``{"tools", "gateway", "caller", "token"}`` — or None (absent, or not the hub's shape)."""
    if not isinstance(payload, dict) or not isinstance(payload.get("launchpad"), dict):
        return None
    value = payload["launchpad"].pop("coa", None)
    if not isinstance(value, dict):
        return None
    tools, gateway, caller = value.get("tools"), value.get("gateway"), value.get("caller")
    if not (isinstance(tools, str) and tools and isinstance(gateway, str) and gateway
            and isinstance(caller, dict)):
        return None
    token = value.get("token")
    return {"tools": tools, "gateway": gateway, "caller": dict(caller),
            "token": token if isinstance(token, str) and token else None}


def launchpad_set_principal(payload):
    """The turn starts: this turn's token (and COA delegation) from the request payload, or
    none (which clears a previous turn's). Returns the token set — hand it to
    ``launchpad_clear_principal``."""
    token, turn = None, None
    if isinstance(payload, dict) and isinstance(payload.get("launchpad"), dict):
        value = payload["launchpad"].get("principal")
        token = value if isinstance(value, str) and value else None
        value = payload["launchpad"].get("turn")
        turn = value if isinstance(value, str) and value else None
    coa = _launchpad_coa_take(payload)
    with _launchpad_principal_lock:
        _launchpad_principal_state["token"] = token
        _launchpad_principal_state["psid"] = _launchpad_principal_psid(token) if token else None
        _launchpad_principal_state["coa"] = coa
        _launchpad_principal_state["origin"] = token
        _launchpad_principal_state["turn"] = turn
    return token


def launchpad_clear_principal(token=None):
    """The turn ends: forget its credentials — unless another turn has set its own since.
    ``token`` is the one the turn STARTED with; a renewal in between does not matter."""
    with _launchpad_principal_lock:
        if token is None or _launchpad_principal_state["origin"] == token:
            for key in _launchpad_principal_state:
                _launchpad_principal_state[key] = None


def launchpad_renew(payload):
    """A renewal the hub sent into a running turn: ``None`` when ``payload`` is not one (it
    is a turn), else whether the fresh credentials were taken — all of them or none, only by
    the running turn the renewal names, and each only where that turn already carries one of
    its kind (a turn without a user is never given a user token). The renewal is removed
    from the payload either way; nothing else of the process state is touched."""
    if not isinstance(payload, dict) or not isinstance(payload.get("launchpad"), dict):
        return None
    if "renew" not in payload["launchpad"]:
        return None
    value = payload["launchpad"].pop("renew")
    if not isinstance(value, dict):
        return False
    turn, principal, coa_token = value.get("turn"), value.get("principal"), value.get("coa")
    if not (isinstance(turn, str) and turn) or (principal is None and coa_token is None):
        return False
    for fresh in (principal, coa_token):
        if fresh is not None and not (isinstance(fresh, str) and fresh):
            return False
    with _launchpad_principal_lock:
        state = _launchpad_principal_state
        if state["turn"] != turn:
            return False
        if principal is not None and not state["token"]:
            return False
        if coa_token is not None and (state["coa"] is None or not state["coa"]["token"]):
            return False
        if principal is not None:
            state["token"] = principal
            state["psid"] = _launchpad_principal_psid(principal)
        if coa_token is not None:
            state["coa"] = {**state["coa"], "token": coa_token}
    return True


@_lp_principal_contextlib.contextmanager
def launchpad_principal_scope(payload):
    """``with launchpad_principal_scope(payload):`` around one invocation's work."""
    token = launchpad_set_principal(payload)
    try:
        yield token
    finally:
        launchpad_clear_principal(token)


async def launchpad_principal_turn(payload, events):
    """An async-generator entrypoint's events with the turn's token set while they run — or,
    for a renewal the hub sent into a running turn, that one answer and nothing of
    ``events`` (the entrypoint's own work never starts)."""
    renewed = launchpad_renew(payload)
    if renewed is not None:
        close = getattr(events, "aclose", None)
        if close is not None:
            await close()
        yield {"launchpad_renewed": renewed}
        return
    token = launchpad_set_principal(payload)
    try:
        async for event in events:
            yield event
    finally:
        launchpad_clear_principal(token)


def _launchpad_principal_current():
    with _launchpad_principal_lock:
        return (_launchpad_principal_state["token"], _launchpad_principal_state["psid"],
                _launchpad_principal_state["coa"])


def _launchpad_principal_message(message, token):
    if isinstance(message, dict) and message.get("method") in _LAUNCHPAD_PRINCIPAL_METHODS:
        params = message.get("params")
        if params is None:
            params = message["params"] = {}
        if isinstance(params, dict):
            meta = params.get("_meta")
            if not isinstance(meta, dict):
                meta = params["_meta"] = {}
            meta[LAUNCHPAD_PRINCIPAL_META_KEY] = token
            return True
    return False


def _launchpad_coa_message(message, coa):
    """The caller reference (and the user's token, when the turn has one) into ``_meta`` of a
    tools/call that names a tool of the COA target; every other message is left alone."""
    if not isinstance(message, dict) or message.get("method") != "tools/call":
        return False
    params = message.get("params")
    name = params.get("name") if isinstance(params, dict) else None
    if not isinstance(name, str) or not name.startswith(coa["tools"]):
        return False
    meta = params.get("_meta")
    if not isinstance(meta, dict):
        meta = params["_meta"] = {}
    meta[LAUNCHPAD_COA_CALLER_META_KEY] = dict(coa["caller"])
    if coa["token"]:
        meta[LAUNCHPAD_COA_TOKEN_META_KEY] = coa["token"]
    return True


def _launchpad_coa_for(url):
    """The turn's COA delegation when ``url`` is the Gateway it was issued for, else None."""
    coa = _launchpad_principal_current()[2]
    if coa is None or not isinstance(url, str):
        return None
    return coa if url.rstrip("/") == coa["gateway"].rstrip("/") else None


def launchpad_principal_body(body, url=None):
    """``body`` (a JSON-RPC message or batch, bytes) with the principal token in ``_meta`` of
    every tools/call / tools/list and — when ``url`` is the Gateway the turn's COA delegation
    was issued for — that delegation in ``_meta`` of the tools/call requests to the COA
    target. ``body`` itself when nothing applies (no token, other methods, not JSON)."""
    token = _launchpad_principal_current()[0]
    coa = _launchpad_coa_for(url)
    if not (token or coa) or not body:
        return body
    try:
        data = _lp_principal_json.loads(body)
    except Exception:
        return body
    changed = False
    for message in data if isinstance(data, list) else [data]:
        if token:
            changed = _launchpad_principal_message(message, token) or changed
        if coa:
            changed = _launchpad_coa_message(message, coa) or changed
    if not changed:
        return body
    return _lp_principal_json.dumps(data, separators=(",", ":")).encode("utf-8")


def _launchpad_with_principal(request):
    """The httpx request the SigV4 auth flow signs: the carrier body + the psid header — the
    principal on tools/call and tools/list, the COA delegation on tools/call of the COA
    target at its Gateway; any other request is signed unchanged."""
    import httpx  # the MCP client's own transport library (a dependency of `mcp`)

    token, psid, coa = _launchpad_principal_current()
    if not token and not coa:
        return request
    body = launchpad_principal_body(request.content, str(request.url))
    if body is request.content:  # nothing of this turn belongs on this request
        return request
    headers = {k: v for k, v in request.headers.items() if k.lower() != "content-length"}
    if psid:
        headers[LAUNCHPAD_POLICY_SESSION_HEADER] = psid
    return httpx.Request(request.method, request.url, headers=headers, content=body,
                         extensions=request.extensions)
# </launchpad-principal-carrier:v1>
