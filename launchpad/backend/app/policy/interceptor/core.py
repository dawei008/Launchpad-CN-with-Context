"""Decision logic of the gateway interceptor (contract
docs/cn/interfaces/policy-principal-contracts.md I1-I4, I7, I8).

Pure over its inputs: the parsed MCP event, a ``BundleSource``, an engine-client factory,
a clock and an audit sink. ``handler.py`` adds the Lambda entry point and the never-raise
wrapper; tests drive this module with fakes.

REQUEST, ``tools/call`` — the check order of contract amendment 3 (the first rule that
decides wins), after the bundle itself (cached, last good kept; none at all → deny
``bundle_unavailable``):

0. a call of the COA target (``<target>___<tool>``) is a person's, and THIS FUNCTION puts
   that person's token on it, or it is not sent (amendments 17 and 18;
   docs/cn/interfaces/coa-delegation.md). The
   hub seals the person's COA access token into the principal token it signs for the turn
   (the ``coa`` claim: ``services/coa_seal.py``); once that token verified and names a
   person, the sealed value is opened with the gateway's seal key (``Bundle.seal_keys``)
   and written to ``coa/user-token``, with a ``coa/caller-ref`` made of the same verified
   claims — the agent identified from the IAM caller, the person's subject as the hub's
   ledger holds it, the hub's display fields. **Whatever the runtime sent under those two
   keys is discarded**: an agent's process never holds the token, and cannot supply one.
   A caller the bundle does not know, no principal token, a token that does not verify, a
   system principal (the hub calling for nobody), a person's token WITHOUT a sealed value
   (the hub said why in ``coa.why``) or with one this function cannot open is denied
   ``coa_identity_required`` / ``principal_invalid`` — before every pass below, so with no
   policy engine attached, under ``log_only``, for an exempt caller and with an empty set
   alike; it is never softened to a ``would_deny``. COA refuses a call without a user's
   token itself; this is the second place, and the only way a token
   reaches COA where an interceptor is attached (amendment 18). This function does not VERIFY the
   token (signature, audience, whether the person may still sign in): COA does. Every
   other tool is decided by the rules below;

1. the calling agent from ``awsPrincipalArn`` (``…:role/<name>`` → ``role_map``; the hub role
   needs a token and takes its workspace from it). An UNKNOWN caller is denied
   ``unknown_caller`` when the gateway's ENFORCE attachment governs the tool, logged as
   ``would_deny``
   (reason ``unknown_caller``) under a log-only one, and passed otherwise;
2. the gateway's attachment (/3) or the caller's workspace block (/2): none → pass, no
   row — the gateway is unguarded. An EXEMPT caller (``role_map[*].exempt``, default =
   ``system``: the system presets — the eval worker; amendment 10) → allow row
   ``system_exempt``, no engine call — unconditional, there is no knob;
3. the principal token in ``params._meta["launchpad/principal"]`` (always stripped before the
   target; the COA delegation keys ``coa/user-token`` / ``coa/caller-ref`` are stripped too
   on every call that is not one of the COA target — docs/cn/interfaces/
   coa-delegation.md; on a call of that target they are step 0's):
   invalid → deny ``principal_invalid``; missing → the agent itself
   (``AgentCore::IamEntity``) for a ``system`` agent, else deny ``principal_missing`` —
   before the session check, since without a token there is no psid to require; a verified
   ``System::"hub"`` principal (the hub's own Gateway reads and the turns it sends for
   nobody, amendment 10) → allow row ``system_exempt``, no engine call, no session
   requirement, nothing recorded for temporal rules. ANY OTHER system principal is refused
   ``principal_invalid`` (``system_principal_retired``): a replay the platform runs is its
   initiator's, a user principal on the ``eval`` / ``canary`` channel, decided like any
   user's call (amendment 16), so a token that names ``System::"eval"`` / ``"canary"``
   comes from a hub or a worker older than this function;
4. the installed set: a /2 block unpublished → deny ``workspace_unpublished``; zero ACTIVE
   policies → ``empty_set_decision`` (``deny``: reason code ``empty_set``; a call without a
   token is answered this before ``principal_missing``); a tool the set neither governs nor
   references → DENIED under a /3 bundle (reason code ``policy``, no engine call: the lists
   are the gateway's ``tools/list`` at the last install, so a target added since is refused
   until a publish, a retire or a mode change installs the set again), and passed without a
   row only under a /1 or /2 bundle;
5. no valid psid while the attached engine has a temporal policy → ``-32602
   policy_session_required``;
6. the engine ``/v1/decide`` (routing in ``engine_client``; ``tsv`` / ``session_started_at``
   from the token, ``context.expect`` from the bundle; time is the engine's): allow → pass;
   deny → the I8 deny; 409 ``session_invalidated`` / ``history_lost`` → the I8 conflict;
   409 ``set_mismatch`` → deny ``temporal_set_mismatch`` and a bundle reload; anything else
   (unreachable, slow, 4xx/5xx) → deny (fail closed).

Mode ``log_only`` turns every deny of steps 1-6 into a pass with a ``would_deny`` (policy)
or ``error`` (failure) row — the break-glass.

RESPONSE: ``tools/call`` on a temporal-referenced tool submits the ``response`` / ``error``
event (output parsed from ``content[].text`` JSON), best effort; ``tools/list`` is
filtered through ``/v1/list-filter`` in enforce mode, unfiltered on any failure (calls are
still decided). The gateway response itself is always passed through unchanged.

Audit (I7): one ``launchpad.policy.decision`` line per decided ``tools/call`` — argument
NAMES only, never a value, a token or a header.
"""

from __future__ import annotations

import copy
import json
import os
import re
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from . import codec
from .bundle import SCHEMA as BUNDLE_SCHEMA
from .bundle import Attachment, Bundle, BundleError, BundleSource, Caller
from .engine_client import EngineClient, EngineRejected, EngineUnavailable, encoded

OUTPUT_VERSION = "1.0"
META_KEY = "launchpad/principal"
# contract amendment 1: ONE namespace for the whole tool-call vocabulary
ACTION_NAMESPACE = "AgentCore::Action"
GATEWAY_ENTITY = "AgentCore::Gateway"
IAM_ENTITY = "AgentCore::IamEntity"
USER_ENTITY = "AgentCore::User"
ROLE_ENTITY = "AgentCore::Role"
SYSTEM_ENTITY = "AgentCore::System"
# The signed-in user's COA access token and the caller reference
# (docs/cn/interfaces/coa-delegation.md). They may
# reach the COA target (``<target>___<tool>``, the target named by the function's
# environment) and nothing else on this gateway.
COA_TOKEN_META_KEY = "coa/user-token"
COA_CALLER_META_KEY = "coa/caller-ref"
COA_TARGET_ENV = "LAUNCHPAD_COA_GATEWAY_TARGET"
TOOL_SEPARATOR = "___"
JSONRPC_DENY_CODE = -32002
JSONRPC_SESSION_REQUIRED_CODE = -32602
DENY_PREFIX = "Tool Execution Denied: Tool call not allowed due to policy enforcement"
DEFAULT_DENY_REASON = "No policy applies to the request (denied by default)."
SESSION_REQUIRED_MESSAGE = "policy_session_required"
CONFLICT_MESSAGE = (
    "ConflictException: the policy session was invalidated by a policy change; "
    "start a new session"
)
TOKEN_TTL_S = 900
TOKEN_TTL_BYOC_S = 300
# the one system principal that is exempt: the hub itself (amendment 16)
SYSTEM_HUB = "hub"
# the token channels of a replay the platform runs for its initiator: the token's `sid` is
# then the replay JOB, which the decision line names (`replay_job`)
REPLAY_CHANNELS = ("eval", "canary")
# the token-less principal of a system agent has no psid; its (stateless) session key uses this
NO_PSID = "none"
# amendment 17: why a call of the COA target is not sent — the `reason_code` of the deny, and
# the sentence the caller reads (it reaches the calling agent's model and its user). The
# hint is chosen by what the hub wrote into the caller reference (`noUserReason`): display
# only — no value of it lets a call through.
COA_IDENTITY_REQUIRED = "coa_identity_required"
COA_NO_PRINCIPAL = "no_principal"
COA_NO_USER_TOKEN = "no_user_token"
COA_NOBODY = "system_principal"
# amendment 18: the principal token carries a sealed token and this function cannot open it
# (a key it does not hold, a value that is not the hub's)
COA_UNREADABLE = "sealed_token_unreadable"
# a call made by an agent other than the one the principal token was signed for: not a
# reason the hub states (a token cannot claim it), so not a string a `coa.why` could equal
COA_PEER = object()
# What the person who asked reads: the refusal names its REASON
# by a stable word the console has a sentence for in its own language
# (`frontend/src/lib/data-identity.ts`), and then says in whole sentences what happened,
# whether asking again helps and who can change it — the calling agent's model retells this
# text, and a bare "this call carries no token" gets retold as "try again in an authorised session".
# The words are `services/coa_delegation`'s reasons where the hub states one; the others are
# this function's own findings.
COA_REASON_PEER = "agent_to_agent"
COA_REASON_NO_PRINCIPAL = "no_principal"
COA_REASON_NOBODY = "system_task"
COA_REASON_UNREADABLE = "sealed_token_unreadable"
COA_REASON_NOT_STATED = "not_stated"
_COA_REASON_OF = {
    COA_NO_PRINCIPAL: COA_REASON_NO_PRINCIPAL,
    COA_NOBODY: COA_REASON_NOBODY,
    COA_UNREADABLE: COA_REASON_UNREADABLE,
}
_NOT_AGAIN = "Asking again will not help"
COA_REASON_SENTENCES = {
    "builtin_admin": "The built-in administrator is not a person the identity provider knows, "
                     f"and data is read only as a person. {_NOT_AGAIN}: sign in with a "
                     "personal account and ask there.",
    "unsupported_runtime": "The way this agent is published cannot carry the identity of the "
                           "person asking, so it reads no data for anyone. Asking again or "
                           "opening another conversation will not help: the agent's owner "
                           "has to publish it from a platform template, as a Harness agent "
                           "or as a Strands agent.",
    "interceptor_missing": "This environment's gateway does not have its interceptor "
                           "attached, and a person's identity reaches the data service "
                           "only through it, so agents here read no data for anyone. "
                           f"{_NOT_AGAIN}: tell an administrator, who attaches it with the "
                           "deployment tool.",
    "token_unavailable": "The identity provider could not be reached for this person's token "
                         "just now. Ask again in a few minutes.",
    "provider_unsupported": "This environment's identity provider cannot issue the token the "
                            f"data service needs, so agents here read no data. {_NOT_AGAIN}: "
                            "tell an administrator.",
    "token_too_large": "This person's token is too large to be carried to the data service. "
                       f"{_NOT_AGAIN}: tell an administrator.",
    "seal_unavailable": "The console could not seal this person's token for this gateway "
                        "just now. Ask again in a few minutes; tell an administrator if it "
                        "keeps happening.",
    COA_REASON_UNREADABLE: "The gateway could not open this person's token. Ask again "
                           "shortly; tell an administrator if it keeps happening.",
    COA_REASON_PEER: "This agent was called by another agent, and an agent called by another "
                     f"agent reads no data for that agent's user. {_NOT_AGAIN}: put the "
                     "question to the agent that has the data tools directly.",
    COA_REASON_NO_PRINCIPAL: "This call does not say whom it is made for (an agent called by "
                             "another agent, or code that does not carry the caller's "
                             f"identity). {_NOT_AGAIN}: tell the agent's owner.",
    COA_REASON_NOBODY: "This call was made for nobody, and data is read only as a person.",
    COA_REASON_NOT_STATED: "The call did not carry the identity of the person it is made "
                           "for. If asking again in a few minutes does not help, tell the "
                           "agent's owner or an administrator.",
}
# the reasons the HUB may state in the principal token (`coa.why`); any other value it
# wrote picks the sentence for "not stated"
_COA_STATED = frozenset({"builtin_admin", "unsupported_runtime", "interceptor_missing",
                         "token_unavailable",
                         "provider_unsupported", "token_too_large", "seal_unavailable"})
_ROLE_ARN = re.compile(
    r"arn:[a-z-]+:(?:iam::(?P<iam>\d{12}):role/(?:[^/]+/)*|"
    r"sts::(?P<sts>\d{12}):assumed-role/)(?P<role>[\w+=,.@-]+)"
)
REASON_MAX = 2000
# the engine's errors[0] when a policy failed to evaluate
EVALUATION_ERROR = "policy_evaluation_error"
# prefix of an engine `errors` entry that is a note on the LOG_ONLY shadow, not an error of
# the decision (engine.rs LOG_ONLY_NOTE)
LOG_ONLY_NOTE = "log_only: "
# engine data-plane limit on list-filter actions[]
LIST_FILTER_MAX_ACTIONS = 1024

Audit = Callable[[dict[str, Any]], None]
EngineFactory = Callable[[Bundle, bytes], EngineClient]


@dataclass
class Deps:
    source: BundleSource
    engine: EngineFactory
    audit: Audit
    clock: Callable[[], float] = time.time


# `Call.mode` of a gateway whose bundle says no policy engine is attached to it
MODE_OFF = "off"


@dataclass
class Call:
    """What one REQUEST/RESPONSE invocation learned — the never-raise wrapper reads ``mode``
    to choose between fail-closed (``enforce``, or nothing known yet) and pass (``log_only``,
    or ``off``: the bundle was read and no policy engine is attached to the gateway)."""

    request_id: str
    gateway_arn: str | None
    mode: str | None = None
    started: float = field(default_factory=time.perf_counter)


# ── event access ───────────────────────────────────────────────────────────


def request_body(event: dict[str, Any]) -> Any:
    return ((event.get("mcp") or {}).get("gatewayRequest") or {}).get("body")


def gateway_mode(bundle: Bundle) -> str | None:
    """What the bundle alone says a call on this gateway is decided under — ``enforce`` /
    ``log_only`` (the attachment's mode), ``off`` (no engine attached), or ``None`` for a
    /1 – /2 bundle, where it depends on the caller's workspace. Set on the ``Call`` as soon
    as the bundle is read, so a failure anywhere after that is answered by the gateway's
    state (``handler._fallback``) and not by how far the request got."""
    if bundle.schema != BUNDLE_SCHEMA:
        return None
    return bundle.attachment.mode if bundle.attachment is not None else MODE_OFF


def caller_arn(event: dict[str, Any]) -> str:
    request = (event.get("mcp") or {}).get("gatewayRequest") or {}
    return str(((request.get("context") or {}).get("identity") or {}).get("awsPrincipalArn")
               or "")


def is_response(event: dict[str, Any]) -> bool:
    return (event.get("mcp") or {}).get("gatewayResponse") is not None


def role_name(arn: str, account: str | None = None) -> str | None:
    """The role name of a caller ARN — ``None`` when it is not a role, or (``account`` given)
    when the role lives in another account: ``role_map`` is keyed by name only, so a
    same-named role elsewhere must never pass for one of ours."""
    match = _ROLE_ARN.fullmatch(arn) or _ROLE_ARN.match(arn)
    if not match:
        return None
    if account is not None and (match["iam"] or match["sts"]) != account:
        return None
    return match["role"]


def coa_tool_prefix() -> str:
    """``<target>___`` of the COA target this gateway fronts; '' = none (every call then
    loses the COA keys)."""
    target = os.environ.get(COA_TARGET_ENV, "").strip()
    return f"{target}{TOOL_SEPARATOR}" if target else ""


def to_coa_target(body: Any) -> bool:
    """Whether ``body`` is a ``tools/call`` of a tool of the COA target."""
    if not isinstance(body, dict) or body.get("method") != "tools/call":
        return False
    prefix = coa_tool_prefix()
    params = body.get("params")
    name = params.get("name") if isinstance(params, dict) else None
    return bool(prefix) and isinstance(name, str) and name.startswith(prefix)


# how `stripped` tells the COA keys THIS function wrote from the ones a runtime sent: a
# `_meta` entry whose value is this very object — nothing that arrives as JSON can be it
_WRITTEN_KEY = "launchpad/coa-written"
_WRITTEN = object()


def stripped(body: Any) -> Any:
    """The body the target sees: ``_meta["launchpad/principal"]`` removed (I2); the COA
    delegation keys removed from everything but a ``tools/call`` of the COA target on which
    THIS function wrote them (``with_user_token``: the user's COA token
    never reaches another tool's backend, and a token a runtime supplied never reaches
    COA); an emptied ``_meta`` dropped — in every element of a (passed) batch too."""
    if isinstance(body, list):
        return [stripped(item) for item in body]
    if not isinstance(body, dict):
        return body
    params = body.get("params")
    meta = params.get("_meta") if isinstance(params, dict) else None
    written = isinstance(meta, dict) and meta.get(_WRITTEN_KEY) is _WRITTEN
    out = copy.deepcopy({**body, "params": {**params, "_meta": {
        k: v for k, v in meta.items() if k != _WRITTEN_KEY}}} if isinstance(meta, dict) else body)
    params = out.get("params")
    if isinstance(params, dict) and isinstance(params.get("_meta"), dict):
        params["_meta"].pop(META_KEY, None)
        if not (written and to_coa_target(out)):
            params["_meta"].pop(COA_TOKEN_META_KEY, None)
            params["_meta"].pop(COA_CALLER_META_KEY, None)
        if not params["_meta"]:
            params.pop("_meta")
    return out


def with_user_token(body: dict[str, Any], *, token: str, caller: dict[str, Any]) -> dict[str, Any]:
    """Amendment 18 — the ONE place ``coa/user-token`` and ``coa/caller-ref`` enter a request:
    ``body`` (a ``tools/call`` of the COA target) with both keys set to what this function
    made of the verified principal token. Whatever the runtime sent under those keys is
    gone: an agent's code cannot hand COA a token, somebody else's or its own."""
    out = copy.deepcopy(body)
    params = out["params"]
    meta = params.get("_meta")
    if not isinstance(meta, dict):
        meta = params["_meta"] = {}
    meta[COA_TOKEN_META_KEY] = token
    meta[COA_CALLER_META_KEY] = caller
    meta[_WRITTEN_KEY] = _WRITTEN  # read by `stripped`, never sent
    return out


_REF_TEXT = re.compile(r"[A-Za-z0-9_.:-]{1,128}\Z")


def coa_delegation_of(bundle: Bundle, claims: dict[str, Any], agent_id: str
                      ) -> tuple[str, dict[str, Any]]:
    """``(the person's COA token, the caller reference)`` out of a VERIFIED principal token's
    ``coa`` claim: the sealed value opened with the gateway's seal key the claim names —
    bound to this very token (``codec.seal_aad``) — and the reference COA is shown: the
    agent this function identified from the IAM caller, the person's subject as the hub's
    ledger holds it (COA refuses a token of anybody else — the two come from different
    places on purpose), and the display fields the hub wrote. Raises ``codec.SealError``."""
    coa = claims[codec.COA_CLAIM]
    key = bundle.seal_keys.get(coa["k"])
    if key is None:
        raise codec.SealError("seal_key_unknown")
    token = codec.open_token(coa["v"], key=key,
                             aad=codec.seal_aad(claims, sub=coa["sub"], kid=coa["k"]))
    caller: dict[str, Any] = {"agentId": agent_id, "userSub": coa["sub"]}
    ref = coa.get("ref") if isinstance(coa.get("ref"), dict) else {}
    for name in ("sessionId", "turn", "entry"):
        value = ref.get(name)
        if isinstance(value, str) and _REF_TEXT.match(value):
            caller[name] = value
    return token, caller


def _opened(deps: Deps, bundle: Bundle, claims: dict[str, Any], agent_id: str
            ) -> tuple[str, dict[str, Any]]:
    """``coa_delegation_of`` — and, ONLY when the token names a seal key this container's
    bundle does not hold, once more over what one ordinary read of the pointer brings
    (``BundleSource.catch_up_for_seal_key``). The hub seals only with a key the live bundle
    names (``services/coa_seal.published_kids``), so a container that does not hold it is
    behind (frozen since before the key was published) and one read catches it up instead
    of refusing the person's call. A key that read did not bring is remembered as not held
    for the bundle's time to live — no read per call — and a pointer that moved backwards is
    not followed. Any other failure to open (another binding, altered bytes) reads nothing.
    Only a verified token of the hub gets here, so a caller cannot make the function read S3
    at will. Raises ``codec.SealError``."""
    try:
        return coa_delegation_of(bundle, claims, agent_id)
    except codec.SealError as exc:
        if exc.code != "seal_key_unknown":
            raise
    fresh = deps.source.catch_up_for_seal_key(str(claims[codec.COA_CLAIM]["k"]))
    if fresh is None:
        raise codec.SealError("seal_key_unknown")
    return coa_delegation_of(fresh, claims, agent_id)


def coa_refusal_reason(why: str, stated: Any = None) -> str:
    """The word for why a call of the data target is not sent, as the caller reads it.
    ``stated`` is the reason the HUB gave in the principal token for sealing no token
    (``coa.why``): display only, and only a word of ``_COA_STATED`` is ever repeated."""
    if why != COA_NO_USER_TOKEN:
        return _COA_REASON_OF[why]
    if stated is COA_PEER:
        return COA_REASON_PEER
    return stated if isinstance(stated, str) and stated in _COA_STATED else COA_REASON_NOT_STATED


def coa_refusal_text(why: str, stated: Any = None) -> str:
    """``coa_identity_required: no data was read (reason: <word>). <sentences>`` — fixed
    text only (nothing a caller wrote is repeated, and no ``]``: the deny text is
    bracketed). The word comes first: the hub keeps 256 characters of a tool's result, and
    the console finds its own sentence by it."""
    reason = coa_refusal_reason(why, stated)
    return (f"{COA_IDENTITY_REQUIRED}: no data was read (reason: {reason}). "
            f"{COA_REASON_SENTENCES[reason]}")


def token_of(body: Any) -> Any:
    params = body.get("params") if isinstance(body, dict) else None
    meta = params.get("_meta") if isinstance(params, dict) else None
    return meta.get(META_KEY) if isinstance(meta, dict) else None


def tool_name(body: Any) -> str | None:
    params = body.get("params") if isinstance(body, dict) else None
    name = params.get("name") if isinstance(params, dict) else None
    return name if isinstance(name, str) and name else None


def arguments(body: Any) -> dict[str, Any]:
    params = body.get("params") if isinstance(body, dict) else None
    args = params.get("arguments") if isinstance(params, dict) else None
    return args if isinstance(args, dict) else {}


# ── what the wire to the engine carries (contract amendment 15) ────────────────────────
#
# The engine reads strict JSON, nested at most 128 deep, in a body of at most 1 MiB. A call
# holds what its caller wrote and a response what the tool answered, and neither is bound
# by that: ``NaN`` / ``Infinity`` (which Python's parser reads), an integer beyond a double,
# a string that is not Unicode text, nesting without end, megabytes. An event the engine
# refuses to read is a call missing from history — a rule that forbids BECAUSE something
# happened would not see it — so the event is always sent, and what cannot travel is sent
# as ``UNCARRIED``: the largest double. No Cedar type holds that number (it is beyond i64
# and beyond the decimal range, and no string, Bool or set) and the engine knows it for
# what it stands for, so the argument that contains it has no Cedar form: a decision is
# the evaluation error that names the argument ("not carried"), a recorded event is
# written without it and its audit line names it.

UNCARRIED = sys.float_info.max
_UNCARRIED_TEXT = json.dumps(UNCARRIED)
# Only an engine that knows the marker may DECIDE on it. The engine before it (0.1.0)
# takes it for a number outside the decimal range and leaves the
# argument out without a word: a rule behind a ``has`` guard then reads "not there" and the
# call goes through — where the same call, sent as it was, was refused. So a decision that
# holds the marker says which wire level it needs (policy-engine ``wire.rs`` ``WIRE``): an
# engine that speaks less refuses the request, and an engine from before the field refuses
# the field itself (its request bodies are closed to unknown fields) — the call fails
# closed. A decision without the marker names no
# level, and any engine serves it.
#
# An event of history names no level: recorded short of a field by an engine that drops
# the marker, it is still the call in history — which that engine's release never had —
# and nothing is decided on it that a readable field would not decide.
WIRE_UNCARRIED = 2
# The name under which the marker is sent when fields of a tool's answer had to be left
# out to send the event at all (``fit``): no name. The engine then takes every field of
# that answer for one it could not read (policy-engine ``values.rs`` ``SHORTENED``).
SHORTENED = ""
# levels of arrays / objects kept below an argument; the engine reads 128 in all
CARRIED_DEPTH = 64
# the engine's limit (policy-engine http.rs MAX_BODY_BYTES), less a margin: ``fit`` counts
# the bytes of each argument, not every comma between them
BODY_BUDGET = (1 << 20) - 4096
_DOUBLE_INTEGERS = int(sys.float_info.max)
# digits of an integer worth reading: more than a double's 309 is UNCARRIED whatever follows
_INTEGER_DIGITS = 400
_MARKS = re.compile(r'["\\\[\]{}]')


def _is_text(value: str) -> bool:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:  # a lone surrogate
        return False
    return True


def carried(value: Any, depth: int = CARRIED_DEPTH) -> Any:
    """``value`` as the engine can be sent it: itself, with ``UNCARRIED`` in the place of
    every number JSON has no text for, every string that is not Unicode text and every array
    / object more than ``depth`` levels down."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, float):
        return value if abs(value) <= UNCARRIED else UNCARRIED  # not NaN, not ±Infinity
    if isinstance(value, int):
        return value if abs(value) <= _DOUBLE_INTEGERS else UNCARRIED
    if isinstance(value, str):
        return value if _is_text(value) else UNCARRIED
    if depth > 0 and isinstance(value, list):
        return [carried(item, depth - 1) for item in value]
    if depth > 0 and isinstance(value, dict):
        named = {key: isinstance(key, str) and _is_text(key) for key in value}
        out = {key: carried(item, depth - 1) for key, item in value.items() if named[key]}
        for key in value:
            if not named[key]:
                # a key that is no text cannot name its value: neither travels — nor does
                # the value of a key its nearest spelling happens to be
                out[str(key).encode("utf-8", "replace").decode()] = UNCARRIED
        return out
    return UNCARRIED


def carried_arguments(arguments_: dict[str, Any]) -> dict[str, Any]:
    """The arguments of a call (or the fields of a tool's output), each ``carried``."""
    return carried(arguments_, CARRIED_DEPTH + 1)


def holds_uncarried(value: Any) -> bool:
    """Whether ``value`` — arguments as they are sent to the engine — holds the marker
    anywhere: put there by ``carried`` or ``fit``, or written by the caller (it is the
    engine that tells those apart from nothing: to it the number is the marker)."""
    if isinstance(value, float):
        return value == UNCARRIED
    if isinstance(value, dict):
        return any(holds_uncarried(item) for item in value.values())
    if isinstance(value, list):
        return any(holds_uncarried(item) for item in value)
    return False


def _shallow(text: str) -> str:
    """JSON ``text`` with ``UNCARRIED`` in the place of every array / object nested deeper
    than an argument is carried — for a text Python's parser cannot read at all (its
    recursion limit). One pass over the quotes, backslashes and brackets. What is inside an
    over-deep part is not read (it is not carried, whatever it is); a text whose over-deep
    part never closes ends where that part begins, and so is not JSON."""
    limit = CARRIED_DEPTH + 1  # the output object itself, then the levels below an argument
    out, start, depth, in_string, escaped = [], 0, 0, False, -1
    for token in _MARKS.finditer(text):
        at, mark = token.start(), token.group()
        if in_string:
            if at == escaped:  # the character a backslash escapes
                continue
            if mark == "\\":
                escaped = at + 1
            elif mark == '"':
                in_string = False
        elif mark == '"':
            in_string = True
        elif mark in "[{":
            depth += 1
            if depth == limit + 1:
                out.append(text[start:at])
                start = len(text)
        elif mark in "]}":
            if depth == limit + 1:
                out.append(_UNCARRIED_TEXT)
                start = at + 1
            depth -= 1
    out.append(text[start:])
    return "".join(out)


def _loads(text: str) -> Any:
    """A tool's JSON text. Raises ``ValueError`` for text that is not JSON."""

    def integer(digits: str) -> Any:
        return int(digits) if len(digits) <= _INTEGER_DIGITS else UNCARRIED

    def read(text_: str) -> Any:
        return json.loads(text_, parse_constant=lambda _name: UNCARRIED, parse_int=integer)

    try:
        return read(text)
    except RecursionError:
        return read(_shallow(text))


def fit(request: dict[str, Any], *groups: dict[str, Any], history: bool = False) -> int:
    """Make the engine request fit the engine's body limit. While it does not, an argument
    becomes ``UNCARRIED``: those of the first of ``groups`` (dicts inside ``request`` — the
    tool's output, then the call's input) before those of the next, the largest first.

    When the names alone are too much, a decision is left to the engine to refuse (it fails
    closed: an argument is never just taken away from a decision). An event of ``history``
    has no such answer to fall back on, so there, last of all, arguments are left out —
    how many is the answer, for the diagnostics line."""
    excess = len(encoded(request)) - BODY_BUDGET
    if excess <= 0:
        return 0
    marker = len(_UNCARRIED_TEXT)
    sized = [(group, {key: len(encoded(value)) for key, value in group.items()})
             for group in groups]
    for group, sizes in sized:
        for key in sorted(sizes, key=sizes.__getitem__, reverse=True):
            if excess <= 0:
                return 0
            if sizes[key] <= marker:  # and so is every argument after it
                break
            group[key] = UNCARRIED
            excess -= sizes[key] - marker
            sizes[key] = marker
    left_out = 0
    for group, sizes in sized if history else ():
        for key in reversed(list(group)):
            if excess <= 0:
                return left_out
            del group[key]
            excess -= len(encoded(key)) + sizes[key] + 2  # `"key":value,` as it was sent
            left_out += 1
    return left_out


def entity(type_name: str, entity_id: str) -> str:
    escaped = str(entity_id).replace("\\", "\\\\").replace('"', '\\"')
    return f'{type_name}::"{escaped}"'


def action_entity(name: str) -> str:
    return entity(ACTION_NAMESPACE, name)


# ── outputs ────────────────────────────────────────────────────────────────


def pass_request(body: Any) -> dict[str, Any]:
    return {"interceptorOutputVersion": OUTPUT_VERSION,
            "mcp": {"transformedGatewayRequest": {"body": stripped(body)}}}


def short_circuit(jsonrpc_id: Any, error: dict[str, Any]) -> dict[str, Any]:
    return {"interceptorOutputVersion": OUTPUT_VERSION, "mcp": {"transformedGatewayResponse": {
        "statusCode": 200, "body": {"jsonrpc": "2.0", "id": jsonrpc_id, "error": error}}}}


def pass_response(event: dict[str, Any], body: Any = None) -> dict[str, Any]:
    response = (event.get("mcp") or {}).get("gatewayResponse") or {}
    return {"interceptorOutputVersion": OUTPUT_VERSION, "mcp": {"transformedGatewayResponse": {
        "statusCode": response.get("statusCode", 200),
        "body": response.get("body") if body is None else body}}}


def deny_error(reason: str, *, decision_id: str, stage: str, reason_code: str,
               policy_id: str | None = None) -> dict[str, Any]:
    return {"code": JSONRPC_DENY_CODE, "message": f"{DENY_PREFIX} [{reason}]",
            "data": {"decision_id": decision_id, "policy_id": policy_id, "stage": stage,
                     "reason_code": reason_code}}


def deny(jsonrpc_id: Any, reason: str, **data: Any) -> dict[str, Any]:
    """The I8 deny with Global's exact text (what ``policy_denials.parse_tool_denial`` reads)."""
    return short_circuit(jsonrpc_id, deny_error(reason, **data))


def evaluation_reason(errors: list[str]) -> str:
    """The reason of an evaluation-error deny: the code, then every error the engine gave —
    which field has no Cedar form of its declared type and why, which kind of failure a
    policy met. The engine's errors hold paths and fixed phrases, never a value of the call
    (amendment 15), so they go to the caller and into the decision line as they are. The
    reason is read between brackets and on one line (``policy_denials``, the console), so a
    bracket is written as a parenthesis and anything unprintable as a space."""
    details = printable("; ".join(e for e in errors[1:] if not e.startswith(LOG_ONLY_NOTE)))
    return (f"{EVALUATION_ERROR}: {details}" if details else EVALUATION_ERROR)[:REASON_MAX]


def printable(text: str) -> str:
    """``text`` as it may stand in a reason: no bracket, nothing unprintable."""
    text = text.translate({ord("["): "(", ord("]"): ")"})
    return "".join(c if c.isprintable() else " " for c in text)


# ── the decision ───────────────────────────────────────────────────────────


@dataclass
class Principal:
    kind: str  # user | system | agent | unknown
    id: str
    entity: str
    parents: list[str]
    attrs: dict[str, Any]
    psid: str | None = None
    jti: str | None = None
    channel: str = "direct"

    tsv: int | None = None
    iat: int | None = None

    @classmethod
    def of_claims(cls, claims: dict[str, Any], engine_id: str | None = None) -> Principal:
        """Amendment 1 entities, with exactly the schema's attributes (a missing required
        one is a fail-closed deny at the engine; extra token ``attrs`` are not forwarded)."""
        p = claims["p"]
        kind, pid = p["kind"], p["id"]
        if kind == "user":
            ent, parents = entity(USER_ENTITY, pid), [entity(ROLE_ENTITY, p["role"])]
            attrs = {"username": pid, "role": p["role"]}
            if p.get("user_id"):
                attrs["user_id"] = p["user_id"]
        else:
            ent, parents, attrs = entity(SYSTEM_ENTITY, pid), [], {}
        session = claims
        if engine_id is not None and "engine_versions" in claims and kind != "system":
            version = claims["engine_versions"].get(engine_id)
            if version is None:
                raise codec.PrincipalTokenError("session_invalidated", "engine session absent")
            session = {"tsv": version, "psid": codec.psid_for(
                claims["ws"], claims["sid"], version, claims["generation"])}
        return cls(kind=kind, id=pid, entity=ent, parents=parents, attrs=attrs,
                   psid=session["psid"], jti=claims["jti"], channel=claims["ch"],
                   tsv=session["tsv"],
                   # a renewed token (`sst`) speaks for the turn that started with another
                   # one: the engine is told when THAT was issued, as it would have been
                   iat=claims.get("sst", claims["iat"]))


# the I7 line spells the gateway mode the Global way (rows carry LOG_ONLY | ENFORCE)
LINE_MODES = {"log_only": "LOG_ONLY", "enforce": "ENFORCE"}


@dataclass
class Row:
    """Accumulates one I7 decision line."""

    call: Call
    ws: str
    agent_id: str | None
    principal: dict[str, str]
    action: str
    mode: str
    input_keys: list[str]
    jsonrpc_id: Any = None
    jti: str | None = None
    psid: str | None = None
    gateway_id: str | None = None  # Global model: every decision names its gateway + engine
    engine_id: str | None = None
    # the verified token's `ch`, and — on a replay channel — the job the turn belongs to
    channel: str | None = None
    replay_job: str | None = None

    def carried(self, claims: dict[str, Any]) -> None:
        """What the line says about the token the call carried (verified claims only)."""
        channel = claims.get("ch")
        self.channel = channel if isinstance(channel, str) else None
        sid = claims.get("sid")
        self.replay_job = (sid[:128] if self.channel in REPLAY_CHANNELS
                           and isinstance(sid, str) and sid else None)

    def decision_id(self) -> str:
        nonce = self.jti or f"req:{self.call.request_id}"
        return codec.decision_id(nonce, self.jsonrpc_id, "final")

    def line(self, decision: str, *, reason: str | None, stage_a: str | None = None,
             stage_bt: str | None = None, determining: list[dict[str, Any]] | None = None,
             event_seq: int | None = None, store_epoch: str | None = None) -> dict[str, Any]:
        determining = determining or []
        return {"launchpad.policy.decision": {
            "decision_id": self.decision_id(), "source": "gateway", "stage": "final",
            "ws": self.ws, "gateway_id": self.gateway_id, "engine_id": self.engine_id,
            "agent_id": self.agent_id, "principal": self.principal,
            "action": self.action, "decision": decision,
            "mode": LINE_MODES.get(self.mode, self.mode),
            "policy_ids": sorted({str(d.get("policy_id")) for d in determining
                                  if d.get("policy_id")}),
            "determining": [f"{d.get('policy_id')}:v{d.get('version')}" for d in determining
                            if d.get("policy_id")],
            "channel": self.channel, "replay_job": self.replay_job,
            "stage_a": stage_a, "stage_bt": stage_bt, "session_psid": self.psid,
            "event_seq": event_seq if isinstance(event_seq, int) else None,
            "store_epoch": store_epoch if isinstance(store_epoch, str) else None,
            "input_keys": self.input_keys,
            "reason": (reason or None) and reason[:REASON_MAX],
            "latency_ms": round(max(0.0, (time.perf_counter() - self.call.started) * 1000), 3),
            "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        }}


def agent_object(caller: Caller, arn: str, *, schema: str = "") -> dict[str, Any]:
    """The I4 ``agent`` object — the same on decide, respond and list-filter (amendment 2)."""
    descriptor = {"entity": entity(IAM_ENTITY, arn), "agent_id": caller.agent_id,
                  "method": caller.method, "system": caller.system}
    # only a /3 request names the workspace: a /2 request stays readable by an engine older than /3
    if schema == "launchpad.policy.gateway/3":
        descriptor["workspace_id"] = caller.ws
    return descriptor


def principal_object(principal: Principal) -> dict[str, Any]:
    return {"entity": principal.entity, "parents": principal.parents, "attrs": principal.attrs}


def _verify(bundle: Bundle, token: str, *, ws: str, agent_id: str, byoc: bool,
            now: float) -> codec.VerifiedToken:
    return codec.verify_token(
        token, bundle.pubkeys(), now=now, workspace_id=ws, env=bundle.env, agent_id=agent_id,
        max_ttl_s=TOKEN_TTL_BYOC_S if byoc else TOKEN_TTL_S,
    )


def _hub_caller(bundle: Bundle, token: Any, now: float) -> tuple[Caller, codec.VerifiedToken]:
    """The hub's own MCP client (console tool tests, ``mcp_client``): its workspace and
    audience come from the token it must carry."""
    if not isinstance(token, str):
        raise codec.PrincipalTokenError("principal_missing")
    _, claims = codec.decode_unverified(token)
    ws, agt = claims.get("ws"), claims.get("agt")
    if not isinstance(ws, str) or not isinstance(agt, str):
        raise codec.PrincipalTokenError("bad_claims", "ws / agt")
    verified = _verify(bundle, token, ws=ws, agent_id=agt, byoc=False, now=now)
    return Caller(role=bundle.hub_role, agent_id="hub", ws=ws, method="hub", system=True,
                  byoc=False), verified


def on_request(event: dict[str, Any], call: Call, deps: Deps) -> dict[str, Any]:
    body = request_body(event)
    if isinstance(body, list):
        return _batch(event, body, call, deps)
    if not isinstance(body, dict) or body.get("method") != "tools/call":
        return pass_request(body)
    jsonrpc_id = body.get("id")
    try:
        bundle, key = deps.source.get()
    except BundleError as exc:
        deps.audit({"launchpad.policy.interceptor": {"event": "bundle_unavailable",
                                                     "detail": exc.code}})
        return deny(jsonrpc_id, "interceptor_error", decision_id=codec.decision_id(
            f"req:{call.request_id}", jsonrpc_id, "final"), stage="final",
            reason_code=exc.code)  # bundle_unavailable | bundle_stale
    if call.gateway_arn and call.gateway_arn != bundle.gateway_arn:
        return deny(jsonrpc_id, "interceptor_error", decision_id=codec.decision_id(
            f"req:{call.request_id}", jsonrpc_id, "final"), stage="final",
            reason_code="gateway_mismatch")
    call.mode = gateway_mode(bundle)
    name = tool_name(body)
    if name is None:
        return pass_request(body)  # not a well-formed call: the gateway answers it
    action = action_entity(name)
    now = deps.clock()
    token = token_of(body)
    arn = caller_arn(event)
    role = role_name(arn, bundle.account)
    input_keys = sorted(str(k) for k in arguments(body))

    verified: codec.VerifiedToken | None = None
    caller = bundle.role_map.get(role) if role else None
    if caller is None and role and role == bundle.hub_role:
        try:
            caller, verified = _hub_caller(bundle, token, now)
        except codec.PrincipalTokenError:
            caller = None
    coa_call = to_coa_target(body)
    if caller is None:
        if coa_call:
            # amendment 17: nobody the bundle knows vouches for this call, so nothing says
            # whom it is made for
            return _coa_refuse(body, call, bundle, deps, name=name, input_keys=input_keys,
                               why=COA_NO_PRINCIPAL, ws="unknown", agent_id=None,
                               principal={"kind": "unknown", "id": role_name(arn) or "unknown"})
        return _unknown_caller(body, call, bundle, action, name, arn, input_keys, deps)

    w = bundle.block_for(caller.ws)
    if coa_call:
        # amendment 17 — before every pass below (no attachment, an exempt caller, the hub's
        # system principal, log_only, an empty set): a call of the COA target is a person's,
        # with that person's token, or it is not sent
        why: str | None = None
        principal_row = {"kind": "agent", "id": caller.agent_id}
        if verified is None:
            if token is None:
                why = COA_NO_PRINCIPAL
            elif not isinstance(token, str):
                why, principal_row = "principal_invalid:malformed", {"kind": "unknown",
                                                                     "id": "invalid-token"}
            else:
                try:
                    verified = _verify(bundle, token, ws=caller.ws, agent_id=caller.agent_id,
                                       byoc=caller.byoc, now=now)
                except codec.PrincipalTokenError as exc:
                    why, principal_row = f"principal_invalid:{exc.code}", {
                        "kind": "unknown", "id": "invalid-token"}
        stated = None
        if verified is not None:
            named = verified.claims["p"]
            principal_row = {"kind": named["kind"], "id": named["id"]}
            sealed = verified.claims.get(codec.COA_CLAIM)
            if named["kind"] == "system":
                why = COA_NOBODY
            elif caller.agent_id != verified.claims.get("agt"):
                # the token verifies for this caller because the caller is in its audience
                # (a declared A2A peer), but it was signed for ANOTHER agent's turn. The
                # sealed token is for the agent the turn was sent to and nobody else:
                # nothing is opened, nothing is written. No exception for the
                # hub's role: its own call carries a token signed for `hub`
                why, stated = COA_NO_USER_TOKEN, COA_PEER
            elif not isinstance(sealed, dict) or "v" not in sealed:
                # the hub sealed no token into this turn's principal token (and said why,
                # or — a hub older than amendment 18, an agent whose spec names no COA
                # tool — said nothing). What the runtime sent under `coa/user-token` does
                # not count: only this function puts a token on a call
                why = COA_NO_USER_TOKEN
                stated = sealed.get("why") if isinstance(sealed, dict) else None
            else:
                try:
                    user_token, reference = _opened(deps, bundle, verified.claims,
                                                    caller.agent_id)
                except codec.SealError:
                    why = COA_UNREADABLE
                else:
                    body = with_user_token(body, token=user_token, caller=reference)
        if why is not None:
            return _coa_refuse(body, call, bundle, deps, name=name, input_keys=input_keys,
                               why=why, ws=caller.ws, agent_id=caller.agent_id,
                               principal=principal_row, engine_id=w.engine_id if w else None,
                               claims=verified.claims if verified is not None else None,
                               stated=stated)
    if w is None:
        return pass_request(body)  # no policy engine attached: the gateway is unguarded
    call.mode = w.mode
    row = Row(call=call, ws=caller.ws, agent_id=caller.agent_id,
              principal={"kind": "agent", "id": caller.agent_id}, action=name, mode=w.mode,
              input_keys=input_keys, jsonrpc_id=jsonrpc_id, gateway_id=bundle.gateway_id,
              engine_id=w.engine_id)
    if caller.exempt and caller.method != "hub":
        # amendment 10: an exempt caller (system presets) is never evaluated — no knob
        deps.audit(row.line("allow", reason="system_exempt"))
        return pass_request(body)

    # the principal (I1)
    if verified is None and isinstance(token, str):
        try:
            verified = _verify(bundle, token, ws=caller.ws, agent_id=caller.agent_id,
                               byoc=caller.byoc, now=now)
        except codec.PrincipalTokenError as exc:
            row.principal = {"kind": "unknown", "id": "invalid-token"}
            return _refuse(body, row, w, deps, reason=f"principal_invalid:{exc.code}",
                           reason_code="principal_invalid", stage="bt")
    elif verified is None and token is not None:
        row.principal = {"kind": "unknown", "id": "invalid-token"}
        return _refuse(body, row, w, deps, reason="principal_invalid:malformed",
                       reason_code="principal_invalid", stage="bt")
    if verified is not None:
        try:
            principal = Principal.of_claims(
                verified.claims, w.engine_id if bundle.schema.endswith("/3") else None)
        except codec.PrincipalTokenError:
            return _conflict(body, row, w, deps, "session_invalidated")
        row.principal = {"kind": principal.kind, "id": principal.id}
        row.jti, row.psid = principal.jti, principal.psid
        row.carried(verified.claims)
        if principal.kind == "system":
            if principal.id != SYSTEM_HUB:
                # amendment 16: `System::"eval"` / `"canary"` and anything else that is
                # not the hub itself. A replay is its initiator's (a user principal); a
                # token that names one of these is an older hub's or worker's, and it
                # decides nothing
                return _refuse(body, row, w, deps,
                               reason="principal_invalid:system_principal_retired",
                               reason_code="principal_invalid", stage="bt")
            # amendment 10: the hub's own call (a
            # console read of the Gateway, a turn it sends for nobody) — exempt from
            # policy: an allow row, no engine call, no session requirement
            deps.audit(row.line("allow", reason="system_exempt"))
            return pass_request(body)
    elif w.active_count == 0:
        if bundle.empty_set_decision == "allow":
            return pass_request(body)
        return _refuse(body, row, w, deps, reason=DEFAULT_DENY_REASON, reason_code="empty_set",
                       stage="final")
    elif caller.system:
        principal = Principal(kind="agent", id=caller.agent_id, entity=entity(IAM_ENTITY, arn),
                              parents=[], attrs={})
    else:
        return _refuse(body, row, w, deps, reason="principal_missing",
                       reason_code="principal_missing", stage="bt")
    if not w.published:
        return _refuse(body, row, w, deps, reason="workspace_unpublished",
                       reason_code="workspace_unpublished", stage="final")
    if w.active_count == 0:
        if bundle.empty_set_decision == "allow":
            return pass_request(body)
        return _refuse(body, row, w, deps, reason=DEFAULT_DENY_REASON, reason_code="empty_set",
                       stage="final")
    if action not in w.governed_actions and action not in w.temporal_referenced_actions:
        if bundle.schema != "launchpad.policy.gateway/3":
            return pass_request(body)
        return _refuse(body, row, w, deps, reason=DEFAULT_DENY_REASON,
                       reason_code="policy", stage="final")
    if w.temporal_count and not principal.psid:
        return _session_required(body, row, w, deps)

    session = codec.session_key(caller.ws, principal.psid or NO_PSID, principal.kind,
                                principal.id)
    request = {
        "ws": w.engine_id, "session": session, "record": False, "action": action,
        "resource": entity(GATEWAY_ENTITY, bundle.gateway_arn),
        "agent": agent_object(caller, arn, schema=bundle.schema),
        "principal": principal_object(principal),
        "context": {"input": carried_arguments(arguments(body)), "agent_id": caller.agent_id,
                    "channel": principal.channel,
                    "expect": {"policy_set_version": w.policy_set_version,
                               "temporal_set_version": w.temporal_set_version}},
    }
    fit(request, request["context"]["input"])
    if holds_uncarried(request["context"]["input"]):
        request["wire"] = WIRE_UNCARRIED
    if principal.tsv is not None:  # amendment 2: the engine's temporal-set and store-epoch checks
        request["tsv"] = principal.tsv
        request["session_started_at"] = principal.iat
    owner_only = verified is not None and action in w.temporal_referenced_actions
    client = deps.engine(bundle, key)
    try:
        answer = client.decide(request, owner_only=owner_only)
    except EngineRejected as exc:
        if exc.code in ("session_invalidated", "history_lost"):
            return _conflict(body, row, w, deps, exc.code)
        if exc.code == "set_mismatch":
            deps.source.refresh(force=True)
            return _failure(body, row, w, deps, "temporal_set_mismatch")
        return _failure(body, row, w, deps, f"engine_{exc.code}")
    except EngineUnavailable as exc:
        return _failure(body, row, w, deps, f"engine_{exc.code}")

    determining = [d for d in answer.get("determining") or [] if isinstance(d, dict)]
    notes = []
    if answer.get("policy_set_version") not in (None, w.policy_set_version):
        # the engine decided on another set than the bundle's —
        # the same situation as a 409 set_mismatch, so in `enforce` it fails closed the same
        # way (an engine that ignored `context.expect` could otherwise decide silently);
        # `log_only` keeps the note and lets the call through
        deps.source.refresh(force=True)
        if w.mode == "enforce":
            return _failure(body, row, w, deps, "temporal_set_mismatch")
        notes.append(f"engine set {answer.get('policy_set_version')} ≠ bundle "
                     f"{w.policy_set_version}")
    errors = [str(e) for e in answer.get("errors") or []]
    if answer.get("log_only_would"):
        # … and, when the engine could not ask the LOG_ONLY statements at all, why
        # (`log_only: <argument>: <why>` — an argument only they read has no Cedar form)
        unasked = [e.removeprefix(LOG_ONLY_NOTE) for e in errors if e.startswith(LOG_ONLY_NOTE)]
        why = f" ({printable('; '.join(unasked))})" if unasked else ""
        notes.append(f"log_only policy would {answer['log_only_would']}{why}")
    facts = {"stage_a": answer.get("stage_a"), "stage_bt": answer.get("stage_bt"),
             "determining": determining, "event_seq": answer.get("event_seq"),
             "store_epoch": answer.get("store_epoch")}
    if answer["decision"] == "allow":
        deps.audit(row.line("allow", reason="; ".join(notes) or None, **facts))
        return pass_request(body)
    active = [d for d in determining if d.get("mode", "active") == "active"]
    reason_code = "policy"
    if errors and errors[0] == EVALUATION_ERROR:
        # an evaluation error is a decided deny, not an outage (no retry); the caller and
        # the log are told everything the engine said of it
        reason, reason_code = evaluation_reason(errors), EVALUATION_ERROR
    elif active:
        reason = f"Policy evaluation denied due to {', '.join(str(d['policy_id']) for d in active)}"
    else:
        reason = DEFAULT_DENY_REASON
    stage = "a" if answer.get("stage_a") == "deny" else "bt"
    if w.mode == "log_only":
        deps.audit(row.line("would_deny", reason="; ".join([reason, *notes]), **facts))
        return pass_request(body)
    deps.audit(row.line("deny", reason="; ".join([reason, *notes]), **facts))
    return deny(body.get("id"), reason, decision_id=row.decision_id(), stage=stage,
                reason_code=reason_code,
                policy_id=str(active[0]["policy_id"]) if active else None)


def _batch(event: dict[str, Any], body: list[Any], call: Call, deps: Deps) -> dict[str, Any]:
    """A JSON-RPC batch is not supported: its calls cannot be decided one by one in a
    single short-circuit. Denied (``batch_unsupported``, one error with ``id: null``) when an
    enforcing workspace with ACTIVE policies applies — the caller's, or any on the gateway when
    the caller is unknown; a pass with a ``would_deny`` row under log-only; else passed."""
    try:
        bundle, _key = deps.source.get()
    except BundleError as exc:
        return short_circuit(None, deny_error(
            "interceptor_error", decision_id=codec.decision_id(f"req:{call.request_id}", None,
                                                               "final"),
            stage="final", reason_code=exc.code))
    call.mode = gateway_mode(bundle)
    role = role_name(caller_arn(event), bundle.account)
    caller = bundle.role_map.get(role) if role else None
    blocks = [bundle.block_for(caller.ws)] if caller else bundle.blocks
    live = [w for w in blocks if w is not None and
            (w.active_count or bundle.schema == "launchpad.policy.gateway/3")]
    if any(to_coa_target(item) for item in body):
        # amendment 17: a call of the COA target is decided one by one or not sent at all —
        # on an unguarded gateway and under log_only too
        call.mode = "enforce"
        row = Row(call=call, ws=caller.ws if caller else "unknown",
                  agent_id=caller.agent_id if caller else None,
                  principal={"kind": "agent", "id": caller.agent_id} if caller else
                  {"kind": "unknown", "id": role or "unknown"},
                  action="(batch)", mode="enforce", input_keys=[], gateway_id=bundle.gateway_id,
                  engine_id=live[0].engine_id if live else None)
        deps.audit(row.line("deny", reason="batch_unsupported"))
        return deny(None, "batch_unsupported", decision_id=row.decision_id(), stage="final",
                    reason_code="batch_unsupported")
    if not live:
        return pass_request(body)
    mode = "enforce" if any(w.mode == "enforce" for w in live) else "log_only"
    call.mode = mode
    row = Row(call=call, ws=caller.ws if caller else "unknown",
              agent_id=caller.agent_id if caller else None,
              principal={"kind": "agent", "id": caller.agent_id} if caller else
              {"kind": "unknown", "id": role or "unknown"},
              action="(batch)", mode=mode, input_keys=[], gateway_id=bundle.gateway_id,
              engine_id=live[0].engine_id)
    if mode == "log_only":
        deps.audit(row.line("would_deny", reason="batch_unsupported"))
        return pass_request(body)
    deps.audit(row.line("deny", reason="batch_unsupported"))
    return deny(None, "batch_unsupported", decision_id=row.decision_id(), stage="final",
                reason_code="batch_unsupported")


def _unknown_caller(body: dict[str, Any], call: Call, bundle: Bundle, action: str, name: str,
                    arn: str, input_keys: list[str], deps: Deps) -> dict[str, Any]:
    enforce, log_only = bundle.any_enforcing(action)
    if not (enforce or log_only):
        return pass_request(body)
    row = Row(call=call, ws="unknown", agent_id=None,
              principal={"kind": "unknown", "id": role_name(arn) or "unknown"}, action=name,
              mode="enforce" if enforce else "log_only", input_keys=input_keys,
              jsonrpc_id=body.get("id"), gateway_id=bundle.gateway_id,
              engine_id=bundle.attachment.engine_id if bundle.attachment else None)
    call.mode = row.mode
    if not enforce:
        deps.audit(row.line("would_deny", reason="unknown_caller"))
        return pass_request(body)
    deps.audit(row.line("deny", reason="unknown_caller"))
    return deny(body.get("id"), "unknown_caller", decision_id=row.decision_id(), stage="a",
                reason_code="unknown_caller")


def _coa_refuse(body: dict[str, Any], call: Call, bundle: Bundle, deps: Deps, *, name: str,
                input_keys: list[str], why: str, ws: str, agent_id: str | None,
                principal: dict[str, str], engine_id: str | None = None,
                claims: dict[str, Any] | None = None, stated: Any = None) -> dict[str, Any]:
    """Amendment 17: a call of the COA target that is not a person's with that person's token.
    Always a deny — the gateway's mode softens a POLICY decision, and this is not one — with
    its own decision line (``ENFORCE``, the engine id when one is attached)."""
    call.mode = "enforce"
    row = Row(call=call, ws=ws, agent_id=agent_id, principal=principal, action=name,
              mode="enforce", input_keys=input_keys, jsonrpc_id=body.get("id"),
              gateway_id=bundle.gateway_id, engine_id=engine_id)
    if claims is not None:
        row.jti = claims.get("jti") if isinstance(claims.get("jti"), str) else None
        row.carried(claims)
    if why.startswith("principal_invalid"):
        reason, reason_code = why, "principal_invalid"
    else:
        reason, reason_code = coa_refusal_text(why, stated), COA_IDENTITY_REQUIRED
    deps.audit(row.line("deny", reason=f"{reason_code}:{why}" if reason_code != "principal_invalid"
                        else why))
    return deny(body.get("id"), reason, decision_id=row.decision_id(), stage="bt",
                reason_code=reason_code)


def _refuse(body: dict[str, Any], row: Row, w: Attachment, deps: Deps, *, reason: str,
            reason_code: str, stage: str) -> dict[str, Any]:
    """A deny the interceptor decides itself (no engine verdict)."""
    if w.mode == "log_only":
        deps.audit(row.line("would_deny", reason=reason))
        return pass_request(body)
    deps.audit(row.line("deny", reason=reason))
    return deny(body.get("id"), reason, decision_id=row.decision_id(), stage=stage,
                reason_code=reason_code)


def _failure(body: dict[str, Any], row: Row, w: Attachment, deps: Deps,
             reason_code: str) -> dict[str, Any]:
    """The engine could not decide: fail closed in enforce, pass + ``error`` row in
    log_only."""
    if w.mode == "log_only":
        deps.audit(row.line("error", reason=reason_code))
        return pass_request(body)
    deps.audit(row.line("deny", reason=reason_code))
    return deny(body.get("id"), reason_code, decision_id=row.decision_id(), stage="final",
                reason_code=reason_code)


def _session_required(body: dict[str, Any], row: Row, w: Attachment,
                      deps: Deps) -> dict[str, Any]:
    if w.mode == "log_only":
        deps.audit(row.line("would_deny", reason=SESSION_REQUIRED_MESSAGE))
        return pass_request(body)
    deps.audit(row.line("deny", reason=SESSION_REQUIRED_MESSAGE))
    return short_circuit(body.get("id"), {"code": JSONRPC_SESSION_REQUIRED_CODE,
                                          "message": SESSION_REQUIRED_MESSAGE})


def _conflict(body: dict[str, Any], row: Row, w: Attachment, deps: Deps,
              code: str) -> dict[str, Any]:
    if w.mode == "log_only":
        deps.audit(row.line("error", reason=code))
        return pass_request(body)
    deps.audit(row.line("deny", reason=code))
    return short_circuit(body.get("id"), {"code": JSONRPC_DENY_CODE, "message": CONFLICT_MESSAGE,
                                          "data": {"reason_code": code}})


# ── RESPONSE ───────────────────────────────────────────────────────────────


def _response_body(event: dict[str, Any]) -> Any:
    return ((event.get("mcp") or {}).get("gatewayResponse") or {}).get("body")


def response_event(response: Any) -> tuple[str, dict[str, Any]] | None:
    """``(kind, output)`` of the executed or short-circuited call, or ``None`` when the
    REQUEST never reached the engine (our own non-policy refusals: nothing was recorded)."""
    if not isinstance(response, dict):
        return None
    error = response.get("error")
    if isinstance(error, dict):
        data = error.get("data") if isinstance(error.get("data"), dict) else {}
        if data.get("reason_code") not in (None, "policy", EVALUATION_ERROR):
            return None
        return "error", {"ok": False}
    result = response.get("result") if isinstance(response.get("result"), dict) else {}
    if result.get("isError") is True:
        return "error", {"ok": False}
    for item in result.get("content") or []:
        if isinstance(item, dict) and item.get("type") == "text":
            try:
                parsed = _loads(item.get("text") or "")
            except ValueError:
                break
            if isinstance(parsed, dict):
                return "response", carried_arguments(parsed)
            break
    # No object could be read: plain text, an array, text around the object, JSON that does
    # not parse, no text at all. The call is recorded — and whatever fields the answer had
    # are fields the engine was not given, so it is told as for a shortened answer: a rule
    # that reads a field of this tool's answers is not answered "it did not say so".
    return "response", {"ok": True, SHORTENED: UNCARRIED}


def on_response(event: dict[str, Any], call: Call, deps: Deps) -> dict[str, Any]:
    # the RESPONSE invocation that follows every REQUEST is where a pending bundle
    # refresh completes (a Lambda freezes between invocations, so a background thread never
    # finishes on its own under spaced traffic) — off the decision path, within its budget
    deps.source.settle()
    body = request_body(event)
    method = body.get("method") if isinstance(body, dict) else None
    if method not in ("tools/call", "tools/list"):
        return pass_response(event)
    try:
        bundle, key = deps.source.get()
    except BundleError:
        return pass_response(event)
    role = role_name(caller_arn(event), bundle.account)
    caller = bundle.role_map.get(role) if role else None
    token = token_of(body)
    now = deps.clock()
    verified = None
    try:
        if caller is None and role and role == bundle.hub_role:
            caller, verified = _hub_caller(bundle, token, now)
        elif caller is not None and isinstance(token, str):
            verified = _verify(bundle, token, ws=caller.ws, agent_id=caller.agent_id,
                               byoc=caller.byoc, now=now)
    except codec.PrincipalTokenError:
        return pass_response(event)
    w = bundle.block_for(caller.ws) if caller else None
    if caller is None or w is None or w.active_count == 0 or verified is None:
        return pass_response(event)
    try:
        principal = Principal.of_claims(
            verified.claims, w.engine_id if bundle.schema.endswith("/3") else None)
    except codec.PrincipalTokenError:
        return pass_response(event)
    if principal.kind == "system":
        # the hub itself is exempt (amendment 10) and a retired system principal's call
        # was refused at REQUEST — either way nothing was decided for a `System` entity, so
        # nothing is recorded or filtered
        return pass_response(event)
    session = codec.session_key(caller.ws, principal.psid or NO_PSID, principal.kind,
                                principal.id)
    client = deps.engine(bundle, key)
    if method == "tools/list":
        return _filter_list(event, bundle, caller, principal, session, w, client, deps)
    name = tool_name(body)
    action = action_entity(name) if name else None
    if action is None or action not in w.temporal_referenced_actions:
        return pass_response(event)
    shape = response_event(_response_body(event))
    if shape is None:
        return pass_response(event)
    kind, output = shape
    submitted = {"ws": w.engine_id, "session": session, "action": action, "kind": kind,
                 "input": carried_arguments(arguments(body)), "output": output,
                 "principal": principal_object(principal),
                 "agent": agent_object(caller, caller_arn(event), schema=bundle.schema),
                 "resource": entity(GATEWAY_ENTITY, bundle.gateway_arn)}
    # the tool's answer gives way before the call's own arguments do
    left_out = fit(submitted, submitted["output"], submitted["input"], history=True)
    if left_out:
        # the engine is told the answer is short — of which fields it cannot know — so a
        # rule that reads a field of this answer is not asked about a field that went
        submitted["output"][SHORTENED] = UNCARRIED
        deps.audit({"launchpad.policy.interceptor": {
            "event": "respond_reduced", "ws": caller.ws, "action": name, "kind": kind,
            "arguments_left_out": left_out, "session_psid": principal.psid}})
    try:
        client.respond(submitted)
    except (EngineRejected, EngineUnavailable) as exc:
        deps.audit({"launchpad.policy.interceptor": {
            "event": "respond_failed", "ws": caller.ws, "action": name, "kind": kind,
            "code": getattr(exc, "code", "unavailable"), "session_psid": principal.psid}})
    return pass_response(event)


def _filter_list(event: dict[str, Any], bundle: Bundle, caller: Caller, principal: Principal,
                 session: str, w: Attachment, client: EngineClient,
                 deps: Deps) -> dict[str, Any]:
    response = _response_body(event)
    result = response.get("result") if isinstance(response, dict) else None
    tools = result.get("tools") if isinstance(result, dict) else None
    if w.mode != "enforce" or not isinstance(tools, list):
        return pass_response(event)
    names = {action_entity(t["name"]): t["name"] for t in tools
             if isinstance(t, dict) and isinstance(t.get("name"), str)}
    governed = [a for a in names if a in w.governed_actions]
    if not governed:
        return pass_response(event)
    if len(governed) > LIST_FILTER_MAX_ACTIONS:
        # over the engine's limit: unfiltered (visibility only — every call is still decided)
        deps.audit({"launchpad.policy.interceptor": {
            "event": "list_filter_skipped", "level": "WARN", "ws": caller.ws,
            "governed": len(governed), "limit": LIST_FILTER_MAX_ACTIONS}})
        return pass_response(event)
    try:
        visible = set(client.list_filter({
            "ws": w.engine_id,
            "agent": agent_object(caller, caller_arn(event), schema=bundle.schema),
            "principal": principal_object(principal), "actions": governed,
            "resource": entity(GATEWAY_ENTITY, bundle.gateway_arn)}, session))
    except (EngineRejected, EngineUnavailable) as exc:
        deps.audit({"launchpad.policy.interceptor": {
            "event": "list_filter_failed", "ws": caller.ws,
            "code": getattr(exc, "code", "unavailable")}})
        return pass_response(event)
    hidden = {names[a] for a in governed if a not in visible}
    kept = [t for t in tools if not (isinstance(t, dict) and t.get("name") in hidden)]
    filtered = copy.deepcopy(response)
    filtered["result"]["tools"] = kept
    return pass_response(event, filtered)
