"""A call of the COA target is a person's, and the interceptor puts that person's token on
it, or it is not sent (docs/cn/interfaces/coa-delegation.md §7).

The hub seals the person's COA access token into the principal token it signs for the turn;
the interceptor opens it once that token verified and writes ``coa/user-token`` and
``coa/caller-ref`` itself. What a runtime sends under those keys is discarded — an agent's
process never holds the token and cannot supply one. The rule holds in every state of the
gateway — no policy engine attached, ``LOG_ONLY``, ``ENFORCE`` — and every other tool is
decided by that state alone.
"""

from __future__ import annotations

import json

import pytest

from app.policy.contracts import codec
from app.policy.interceptor import core, handler
from app.policy.interceptor.bundle import seal_key_key
from tests.coa_delegation.conftest import synthetic_jwt
from tests.policy_principal.conftest import hmac_key, signer  # noqa: F401 — fixtures
from tests.policy_principal.test_interceptor import (
    BUCKET,
    GW,
    PAYOUT,
    STATELESS_TOOL,
    World,
    _claims,
    call_event,
    error_of,
)

USER_TOKEN = synthetic_jwt("sub-ada")
# what an agent's own code puts under the key: somebody else's token, or one of its making
FORGED = synthetic_jwt("sub-mallory")
TOKEN_KEY, CALLER_KEY = "coa/user-token", "coa/caller-ref"
COA_TOOL = "coa___query"
COA_ACTION = f'AgentCore::Action::"{COA_TOOL}"'
EVAL_WORKER_ARN = "arn:aws-cn:iam::123456789012:role/launchpad-agent-eval-worker-0a1b2c3d"
STRANGER_ARN = "arn:aws-cn:iam::123456789012:role/somebody-with-gateway-access"
STATES = ["off", "log_only", "enforce"]
SEAL_KID, SEAL_KEY = "s1900000000-0a1b2c3d", bytes(range(32))
REF = {"sessionId": "ses_42", "turn": "t-7", "entry": "console"}


@pytest.fixture(autouse=True)
def coa_target(monkeypatch):
    monkeypatch.setenv(core.COA_TARGET_ENV, "coa")


def gateway(signer, hmac_key, state: str) -> World:  # noqa: F811
    """A gateway with no engine attached (``off``), or one whose engine governs the COA tool
    and allows every call (so that a deny below is the identity rule's, not a policy's) —
    with one seal key, named in its bundle."""
    world = World(signer, hmac_key, mode=state)
    world.objects[(BUCKET, seal_key_key(GW, SEAL_KID))] = SEAL_KEY
    world.bundle["seal"] = {"keys": [SEAL_KID]}
    if world.bundle["attachment"] is not None:
        world.bundle["attachment"]["governed_actions"].append(COA_ACTION)
    world.publish(world.bundle)
    return world


def person(world: World, claims: dict | str | None = None, *, user_token: str | None = USER_TOKEN,
           sub: str = "sub-ada", why: str | None = None, ref: dict | None = None,
           kid: str = SEAL_KID, key: bytes = SEAL_KEY) -> str:
    """The principal token the hub signs for a person's turn: ``user_token`` sealed into
    it (amendment 18) — or, ``user_token=None``, the reason there is none (``why``), or no
    ``coa`` claim at all."""
    claims = _claims(claims) if isinstance(claims, str) else dict(
        claims or _claims("user_member_chat"))
    if user_token is not None:
        sealed = codec.seal_token(user_token, key=key,
                                  aad=codec.seal_aad(claims, sub=sub, kid=kid))
        claims["coa"] = {"sub": sub, "k": kid, "v": sealed, "ref": dict(REF if ref is None
                                                                        else ref)}
    elif why is not None:
        claims["coa"] = {"why": why}
    return world.token(claims)


def coa_event(token: str | None, *, user_token: object = FORGED, reason: str | None = None,
              arn: str | None = None) -> dict:
    """A ``tools/call`` of the COA target as a runtime sends it: ``token`` is the principal
    token it carries; ``user_token`` / ``reason`` are what ITS code wrote under the COA keys
    (by default a token of its own making, and a caller reference naming somebody)."""
    event = call_event(token, tool=COA_TOOL, **({"arn": arn} if arn else {}))
    meta = event["mcp"]["gatewayRequest"]["body"]["params"].setdefault("_meta", {})
    caller = {"agentId": "self-reported", "sessionId": "s" * 40, "turn": "t-1"}
    if user_token is not None:
        meta[TOKEN_KEY] = user_token
        caller["userSub"] = "sub-mallory"
    if reason is not None:
        caller["noUserReason"] = reason
    meta[CALLER_KEY] = caller
    return event


def sent(out: dict) -> dict:
    """The ``_meta`` of the call the gateway forwards to COA."""
    return out["mcp"]["transformedGatewayRequest"]["body"]["params"]["_meta"]


def refused(world: World, event: dict, code: str) -> dict:
    """The call was denied with ``code`` and never forwarded; returns the JSON-RPC error."""
    out = world.run(event)
    assert "transformedGatewayRequest" not in out["mcp"], out
    error = error_of(out)
    assert error is not None and error["data"]["reason_code"] == code, error
    assert not [r for r in world.requests if r[0] == "/v1/decide"]  # the engine was not asked
    (row,) = world.decisions()
    assert (row["decision"], row["mode"], row["action"]) == ("deny", "ENFORCE", COA_TOOL)
    said = json.dumps([out, world.audit])
    assert USER_TOKEN not in said and FORGED not in said
    return error


# ─── a person's call goes through, with the token the hub sealed ───────────────


@pytest.mark.parametrize("state", STATES)
def test_a_persons_call_is_sent_with_the_token_the_hub_sealed(signer, hmac_key, state):  # noqa: F811
    world = gateway(signer, hmac_key, state)
    out = world.run(coa_event(person(world)))
    meta = sent(out)
    assert meta[TOKEN_KEY] == USER_TOKEN  # byte for byte what the hub sealed
    # the reference is made of the verified token alone: the IAM-verified agent, the
    # person's subject as the hub's ledger holds it, the hub's display fields
    assert meta[CALLER_KEY] == {"agentId": "ag_hrhelp01", "userSub": "sub-ada", **REF}
    # the principal token is not forwarded, and nothing of this function's bookkeeping is
    assert not [key for key in meta if key.startswith("launchpad/")]
    assert FORGED not in json.dumps(out) and "self-reported" not in json.dumps(out)
    if state == "off":
        assert world.decisions() == []  # nothing decided: no engine attached
    else:
        assert [d["decision"] for d in world.decisions()] == ["allow"]


@pytest.mark.parametrize("carried", [None, FORGED, USER_TOKEN, "", 7, {"a": 1}])
def test_what_the_runtime_sends_under_the_keys_is_discarded(signer, hmac_key, carried):  # noqa: F811
    """With or without a token of its own, the same as the sealed one or another: the call
    reaches COA with the sealed one — an agent's code cannot supply, replace or withhold it."""
    world = gateway(signer, hmac_key, "enforce")
    event = coa_event(person(world), user_token=carried, reason="builtin_admin")
    if carried is None:
        del event["mcp"]["gatewayRequest"]["body"]["params"]["_meta"][CALLER_KEY]
    meta = sent(world.run(event))
    assert meta[TOKEN_KEY] == USER_TOKEN
    assert meta[CALLER_KEY] == {"agentId": "ag_hrhelp01", "userSub": "sub-ada", **REF}


def test_a_call_without_any_meta_of_its_own_gets_one(signer, hmac_key):  # noqa: F811
    world = gateway(signer, hmac_key, "off")
    event = coa_event(person(world))
    params = event["mcp"]["gatewayRequest"]["body"]["params"]
    params["_meta"] = {"launchpad/principal": params["_meta"]["launchpad/principal"]}
    assert sent(world.run(event))[TOKEN_KEY] == USER_TOKEN


def test_a_replays_call_is_sent_as_its_initiator(signer, hmac_key):  # noqa: F811
    world = gateway(signer, hmac_key, "enforce")
    out = world.run(coa_event(person(world, "user_member_replay",
                                     ref={"turn": "replay:evj_0f6c2a1e9b7d",
                                          "entry": "replay"})))
    assert sent(out)[CALLER_KEY] == {"agentId": "ag_hrhelp01", "userSub": "sub-ada",
                                     "turn": "replay:evj_0f6c2a1e9b7d", "entry": "replay"}
    (row,) = world.decisions()
    assert (row["decision"], row["channel"], row["replay_job"]) == (
        "allow", "eval", "evj_0f6c2a1e9b7d")


@pytest.mark.parametrize("held", ["not-a-token", "a.b.c", "x" * 1500])
def test_what_the_sealed_token_is_worth_is_coas_to_judge(signer, hmac_key, held):  # noqa: F811
    """The interceptor opens what the hub sealed and does not verify it: a value COA will
    refuse still reaches COA, which says why — a second, different verdict here would hide
    COA's reason from the caller and from COA's audit."""
    world = gateway(signer, hmac_key, "enforce")
    assert sent(world.run(coa_event(person(world, user_token=held))))[TOKEN_KEY] == held


@pytest.mark.parametrize("ref", [
    {"sessionId": "has space", "turn": "t-7", "entry": "console"},
    {"sessionId": "x" * 129, "turn": 7, "entry": {"a": 1}},
    {},
])
def test_a_display_field_that_is_not_one_is_left_out_and_costs_nothing(signer, hmac_key, ref):  # noqa: F811
    world = gateway(signer, hmac_key, "off")
    claims = _claims("user_member_chat")
    sealed = codec.seal_token(USER_TOKEN, key=SEAL_KEY,
                              aad=codec.seal_aad(claims, sub="sub-ada", kid=SEAL_KID))
    claims["coa"] = {"sub": "sub-ada", "k": SEAL_KID, "v": sealed, "ref": ref}
    meta = sent(world.run(coa_event(world.token(claims))))
    assert meta[TOKEN_KEY] == USER_TOKEN
    kept = {k: v for k, v in ref.items() if k == "turn" and v == "t-7" or k == "entry"
            and v == "console"}
    assert meta[CALLER_KEY] == {"agentId": "ag_hrhelp01", "userSub": "sub-ada", **kept}


# ─── everything else is not sent, in every state of the gateway ────────────────


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("claims", ["user_member_chat", "user_admin_console",
                                    "user_member_replay"])
def test_a_persons_call_the_hub_sealed_no_token_for_is_not_sent(signer, hmac_key, state,  # noqa: F811
                                                                  claims):
    """A principal token that names a person and carries no sealed token — whatever the
    runtime wrote under ``coa/user-token`` itself."""
    for carried in (FORGED, None):
        world = gateway(signer, hmac_key, state)
        error = refused(world, coa_event(person(world, claims, user_token=None),
                                         user_token=carried), "coa_identity_required")
        assert "coa_identity_required: no data was read (reason: not_stated). " in error["message"]
        (row,) = world.decisions()
        named = _claims(claims)["p"]
        assert row["principal"] == {"kind": named["kind"], "id": named["id"]}
        assert row["reason"] == "coa_identity_required:no_user_token"
        assert row["engine_id"] == (None if state == "off" else "pe_0123456789ab")


@pytest.mark.parametrize(("stated", "reason", "hint"), [
    ("builtin_admin", "builtin_admin", "sign in with a personal account"),
    ("unsupported_runtime", "unsupported_runtime",
     "publish it from a platform template, as a Harness agent or as a Strands agent."),
    # the ledger knows of no interceptor and one is in the path all the same
    ("interceptor_missing", "interceptor_missing",
     "does not have its interceptor attached"),
    ("token_unavailable", "token_unavailable", "Ask again in a few minutes"),
    ("provider_unsupported", "provider_unsupported", "cannot issue the token"),
    ("token_too_large", "token_too_large", "too large"),
    ("seal_unavailable", "seal_unavailable", "could not seal"),
    ("agent_to_agent", "not_stated", "did not carry the identity of the person"),
    ("something_new", "not_stated", "did not carry the identity of the person"),
    (None, "not_stated", "did not carry the identity of the person"),
])
def test_the_hubs_reason_picks_the_sentence_and_nothing_else(signer, hmac_key, stated, reason,  # noqa: F811
                                                             hint):
    world = gateway(signer, hmac_key, "off")
    # … and what the RUNTIME says the reason is picks nothing
    error = refused(world, coa_event(person(world, user_token=None, why=stated),
                                     user_token=None, reason="builtin_admin"),
                    "coa_identity_required")
    # the word comes first — the console finds its own sentence by it, within the 256
    # characters the hub keeps of a tool's result — and the sentences follow
    assert (f"[coa_identity_required: no data was read (reason: {reason}). "
            in error["message"])
    assert error["message"].index(f"(reason: {reason})") < 200
    assert hint in error["message"]
    assert error["message"].endswith(".]") and error["message"].count("]") == 1
    if stated != "builtin_admin":
        assert "built-in administrator" not in error["message"]
    if stated != reason:
        assert stated is None or stated not in error["message"]  # only a known word is named


# a model retells a bare refusal as "try again in an authorised session": a
# refusal that asking again does not change says so, and one that it does says when
RETRY_HELPS = {"token_unavailable", "sealed_token_unreadable", "seal_unavailable"}


@pytest.mark.parametrize("reason", sorted(core.COA_REASON_SENTENCES))
def test_every_refusal_says_whether_asking_again_helps(reason):
    sentence = core.COA_REASON_SENTENCES[reason]
    assert "]" not in sentence and "[" not in sentence and sentence.endswith(".")
    if reason in RETRY_HELPS:
        assert "Ask again" in sentence and "will not help" not in sentence
    elif reason == core.COA_REASON_NOBODY:
        assert "nobody" in sentence  # no person reads it
    elif reason == core.COA_REASON_NOT_STATED:
        # nothing is known: an upgrade's few minutes, or an agent that never declared the tool
        assert "If asking again in a few minutes does not help, tell" in sentence
    else:
        assert "will not help" in sentence
        assert "authorised" not in sentence and "authorized" not in sentence


def test_every_way_the_data_call_is_refused_has_a_word_and_a_sentence():
    whys = [(core.COA_NO_PRINCIPAL, None), (core.COA_NOBODY, None), (core.COA_UNREADABLE, None),
            (core.COA_NO_USER_TOKEN, core.COA_PEER), (core.COA_NO_USER_TOKEN, None),
            *[(core.COA_NO_USER_TOKEN, stated) for stated in sorted(core._COA_STATED)]]
    named = set()
    for why, stated in whys:
        reason = core.coa_refusal_reason(why, stated)
        named.add(reason)
        assert core.coa_refusal_text(why, stated) == (
            f"coa_identity_required: no data was read (reason: {reason}). "
            f"{core.COA_REASON_SENTENCES[reason]}")
    assert named == set(core.COA_REASON_SENTENCES)


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("case", ["another-key", "unknown-kid", "another-token", "another-sub",
                                  "altered", "not-sealed"])
def test_a_sealed_token_that_does_not_open_is_not_sent(signer, hmac_key, state, case):  # noqa: F811
    """Sealed under a key the gateway does not hold, copied from another principal token,
    put beside another person's subject, altered: refused here — never replaced by what the
    runtime carries."""
    world = gateway(signer, hmac_key, state)
    claims = _claims("user_member_chat")
    kid, key, sub, bound = SEAL_KID, SEAL_KEY, "sub-ada", claims
    if case == "another-key":
        key = bytes(32)
    elif case == "unknown-kid":
        kid = "s1900009999-0a1b2c3d"
    elif case == "another-token":
        bound = {**claims, "jti": "f" * 32}
    sealed = codec.seal_token(USER_TOKEN, key=key, aad=codec.seal_aad(bound, sub=sub, kid=kid))
    if case == "another-sub":
        sub = "sub-bob"
    elif case == "altered":
        sealed = sealed[:-2] + ("AA" if not sealed.endswith("AA") else "BB")
    elif case == "not-sealed":
        sealed = "bm90LXNlYWxlZA"
    claims["coa"] = {"sub": sub, "k": kid, "v": sealed}
    error = refused(world, coa_event(world.token(claims)), "coa_identity_required")
    assert "(reason: sealed_token_unreadable). The gateway could not open" in error["message"]
    assert world.decisions()[0]["reason"] == "coa_identity_required:sealed_token_unreadable"


@pytest.mark.parametrize("coa", [
    "sealed", 7, [], {}, {"why": "Not A Code"}, {"why": "builtin_admin", "v": "AAAA"},
    {"sub": "sub-ada", "k": SEAL_KID}, {"sub": "", "k": SEAL_KID, "v": "AAAA"},
    {"sub": "sub-ada", "k": "UPPER", "v": "AAAA"}, {"sub": "sub-ada", "k": SEAL_KID, "v": ""},
    {"sub": "sub-ada", "k": SEAL_KID, "v": "AAAA", "ref": "x"},
    {"sub": "sub-ada", "k": SEAL_KID, "v": "AAAA", "extra": 1},
])
def test_a_token_whose_coa_claim_is_not_the_hubs_shape_does_not_verify(signer, hmac_key, coa):  # noqa: F811
    world = gateway(signer, hmac_key, "off")
    claims = _claims("user_member_chat")
    claims["coa"] = coa
    error = refused(world, coa_event(world.token(claims)), "principal_invalid")
    assert error["message"].startswith(core.DENY_PREFIX + " [principal_invalid:bad_claims")


def test_a_system_principal_cannot_carry_a_sealed_token(signer, hmac_key):  # noqa: F811
    world = gateway(signer, hmac_key, "off")
    refused(world, coa_event(person(world, "system_hub")), "principal_invalid")


@pytest.mark.parametrize("state", STATES)
def test_a_call_without_a_principal_token_is_not_sent(signer, hmac_key, state):  # noqa: F811
    """A peer reached over A2A, code that does not carry the caller's identity: with or
    without a user token of its own making."""
    for user_token in (None, FORGED):
        world = gateway(signer, hmac_key, state)
        error = refused(world, coa_event(None, user_token=user_token), "coa_identity_required")
        assert "does not say whom it is made for" in error["message"]
        assert world.decisions()[0]["reason"] == "coa_identity_required:no_principal"


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("token", ["garbage", "a.b.c", 7, {"p": "user"}, "", "expired",
                                   "another-agents"])
def test_a_principal_token_that_does_not_verify_is_not_sent(signer, hmac_key, state, token):  # noqa: F811
    """Also under LOG_ONLY, where a bad token on another tool is passed with a would_deny —
    and although the token carries a sealed value that would open."""
    world = gateway(signer, hmac_key, state)
    if token == "expired":
        claims = _claims("user_member_chat")
        claims.update(iat=claims["iat"] - 5000, exp=claims["exp"] - 5000)
        token = person(world, claims)
    elif token == "another-agents":
        claims = _claims("user_member_chat")
        claims.update(agt="ag_other001", aud=["ag_other001"])
        token = person(world, claims)
    event = coa_event(None)
    event["mcp"]["gatewayRequest"]["body"]["params"]["_meta"]["launchpad/principal"] = token
    error = refused(world, event, "principal_invalid")
    assert error["message"].startswith(core.DENY_PREFIX + " [principal_invalid:")
    assert world.decisions()[0]["principal"] == {"kind": "unknown", "id": "invalid-token"}


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("claims", ["system_hub", "system_eval", "system_canary"])
def test_a_system_principals_call_is_not_sent(signer, hmac_key, state, claims):  # noqa: F811
    """The hub calling for nobody (and the retired replay principals): no data is read for
    nobody — with a user token attached by the runtime or not."""
    for user_token in (None, FORGED):
        world = gateway(signer, hmac_key, state)
        error = refused(world, coa_event(world.token(_claims(claims)), user_token=user_token),
                        "coa_identity_required")
        assert "(reason: system_task). This call was made for nobody" in error["message"]
        assert world.decisions()[0]["principal"]["kind"] == "system"


@pytest.mark.parametrize("state", STATES)
def test_an_exempt_callers_call_is_not_sent_either(signer, hmac_key, state):  # noqa: F811
    """A system preset passes every policy without a token; that is not an identity at COA."""
    world = gateway(signer, hmac_key, state)
    refused(world, coa_event(None, user_token=None, arn=EVAL_WORKER_ARN),
            "coa_identity_required")


@pytest.mark.parametrize("state", STATES)
def test_a_caller_the_bundle_does_not_know_is_not_sent(signer, hmac_key, state):  # noqa: F811
    world = gateway(signer, hmac_key, state)
    error = refused(world, coa_event(person(world), arn=STRANGER_ARN), "coa_identity_required")
    assert "does not say whom it is made for" in error["message"]
    assert world.decisions()[0]["principal"] == {"kind": "unknown",
                                                 "id": "somebody-with-gateway-access"}


@pytest.mark.parametrize("state", STATES)
def test_a_batch_with_a_coa_call_is_not_sent(signer, hmac_key, state):  # noqa: F811
    world = gateway(signer, hmac_key, state)
    event = coa_event(person(world))
    one = event["mcp"]["gatewayRequest"]["body"]
    other = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": STATELESS_TOOL, "arguments": {}}}
    event["mcp"]["gatewayRequest"]["body"] = [other, one]
    error = error_of(world.run(event))
    assert error is not None and error["data"]["reason_code"] == "batch_unsupported"
    assert world.decisions()[0]["decision"] == "deny"


# ─── when the function itself fails ────────────────────────────────────────────


@pytest.mark.parametrize("where", ["coa_delegation_of", "with_user_token", "_verify"])
@pytest.mark.parametrize("state", STATES)
def test_a_failure_of_the_function_never_sends_a_coa_call(signer, hmac_key, state, where,  # noqa: F811
                                                          monkeypatch):
    """The never-raise wrapper sends a call on where nothing is enforced; never a COA call —
    what it could send is the request as the runtime wrote it."""
    world = gateway(signer, hmac_key, state)

    def broken(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr(core, where, broken)
    out = world.run(coa_event(person(world)))
    assert "transformedGatewayRequest" not in out["mcp"], out
    assert error_of(out)["data"]["reason_code"] == "interceptor_error"


@pytest.mark.parametrize("state", STATES)
def test_a_failure_on_a_batch_never_passes_the_coa_call_in_it(signer, hmac_key, state,  # noqa: F811
                                                             monkeypatch):
    """A batch is denied when it holds a COA call; the function failing before it got that
    far must not send the batch instead. A batch WITHOUT one follows the gateway's state like
    a single call does (``handler._fallback``): sent on where nothing is enforced, denied
    under ``ENFORCE``."""
    world = gateway(signer, hmac_key, state)
    event = coa_event(person(world))
    one = event["mcp"]["gatewayRequest"]["body"]
    other = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": STATELESS_TOOL, "arguments": {}}}

    def broken(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr(core, "role_name", broken)
    event["mcp"]["gatewayRequest"]["body"] = [other, one]
    out = world.run(event)
    assert "transformedGatewayRequest" not in out["mcp"], out
    error = error_of(out)
    assert error is not None and error["data"]["reason_code"] == "interceptor_error"
    event["mcp"]["gatewayRequest"]["body"] = [other, dict(other, id=3)]
    assert ("transformedGatewayRequest" in world.run(event)["mcp"]) is (state != "enforce")


@pytest.mark.parametrize("mode", ["off", "log_only", "enforce", None])
def test_the_never_raise_wrapper_sends_no_coa_call_in_any_state(mode):
    """``handler._fallback`` itself, whatever the ``Call`` learned before the failure."""
    call = core.Call(request_id="r-1", gateway_arn=None, mode=mode)
    for event in (coa_event(None, user_token=None), coa_event("a.b.c")):
        out = handler._fallback(event, call)
        assert "transformedGatewayRequest" not in out["mcp"], out
        assert error_of(out)["data"]["reason_code"] == "interceptor_error"
    # another target's tool: only the gateway's state decides
    other = handler._fallback(call_event(None, tool=STATELESS_TOOL), call)
    assert ("transformedGatewayRequest" in other["mcp"]) is (mode in ("off", "log_only"))


def test_an_engine_that_cannot_be_reached_keeps_the_gateways_mode(signer, hmac_key):  # noqa: F811
    """Past the identity rule a COA call is decided like any other: an engine that does not
    answer passes it under LOG_ONLY — WITH the token this function wrote — and denies it
    under ENFORCE."""
    from app.policy.interceptor.engine_client import EngineUnavailable

    class Down:
        def decide(self, *_a, **_k):
            raise EngineUnavailable("unreachable")

    for state, passed in (("log_only", True), ("enforce", False)):
        world = gateway(signer, hmac_key, state)
        world.deps.engine = lambda *_a, **_k: Down()
        out = world.run(coa_event(person(world)))
        assert ("transformedGatewayRequest" in out["mcp"]) is passed, state
        if passed:
            assert sent(out)[TOKEN_KEY] == USER_TOKEN
        # … and one the hub sealed nothing for is denied by the rule itself, not the failure
        refusal = error_of(world.run(coa_event(person(world, user_token=None))))
        assert refusal is not None and refusal["data"]["reason_code"] == "coa_identity_required"


def test_a_gateway_without_a_coa_target_has_no_such_rule(signer, hmac_key, monkeypatch):  # noqa: F811
    """No target named in the function's environment: there is no COA call to decide (and
    both keys are stripped from everything, so nothing reaches a target under that name)."""
    monkeypatch.setenv(core.COA_TARGET_ENV, "")
    world = gateway(signer, hmac_key, "off")
    for token in (None, person(world)):
        out = world.run(coa_event(token))
        said = json.dumps(out["mcp"]["transformedGatewayRequest"]["body"])
        assert TOKEN_KEY not in said and CALLER_KEY not in said
        assert USER_TOKEN not in said and FORGED not in said


# ─── every other tool: the gateway's state alone decides ───────────────────────


@pytest.mark.parametrize("tool", [PAYOUT, STATELESS_TOOL, "coax___query", "x___coa___query",
                                  "coa"])
def test_an_unguarded_gateway_decides_another_tool_by_its_state_alone(signer, hmac_key, tool):  # noqa: F811
    world = gateway(signer, hmac_key, "off")
    for token in (None, world.token(), person(world), "garbage"):
        event = call_event(None, tool=tool)
        meta = event["mcp"]["gatewayRequest"]["body"]["params"].setdefault("_meta", {})
        meta[TOKEN_KEY], meta[CALLER_KEY] = FORGED, {"userSub": "sub-mallory"}
        if token is not None:
            meta["launchpad/principal"] = token
        out = world.run(event)
        assert "transformedGatewayRequest" in out["mcp"], (tool, token)
        # the person's token goes to the COA target and nowhere else — sealed or carried
        said = json.dumps(out)
        assert USER_TOKEN not in said and FORGED not in said and TOKEN_KEY not in said
    assert world.decisions() == []


def test_another_tool_keeps_its_log_only_and_exempt_answers(signer, hmac_key):  # noqa: F811
    world = gateway(signer, hmac_key, "log_only")
    out = world.run(call_event(None, tool=PAYOUT))  # no token: a would_deny, and passed
    assert "transformedGatewayRequest" in out["mcp"]
    assert [d["decision"] for d in world.decisions()] == ["would_deny"]
    world = gateway(signer, hmac_key, "enforce")
    out = world.run(call_event(None, tool=PAYOUT, arn=EVAL_WORKER_ARN))  # the exempt preset
    assert "transformedGatewayRequest" in out["mcp"]
    assert [d["reason"] for d in world.decisions()] == ["system_exempt"]
    out = world.run(call_event(world.token(_claims("system_hub")), tool=PAYOUT))
    assert "transformedGatewayRequest" in out["mcp"]


def test_the_fallback_names_no_mode_for_a_coa_call():
    """``_fallback`` with no ``Call`` at all (the dependencies could not be built)."""
    event = coa_event(None)
    out = handler._fallback(event, None)
    assert out["mcp"]["transformedGatewayResponse"]["body"]["error"]["data"][
        "reason_code"] == "interceptor_error"
