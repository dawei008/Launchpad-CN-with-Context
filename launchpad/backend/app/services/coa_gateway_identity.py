"""The interceptor on a gateway that fronts the COA target (contract amendment 18;
docs/cn/interfaces/coa-delegation.md §7).

The person's COA token reaches COA only through the gateway interceptor:
the hub seals it into the principal token, the interceptor opens it. So a gateway with the
COA target needs the interceptor ATTACHED whether or not a policy engine is.

Who attaches it: **a command, never this process on its own** (
``UpdateGateway`` rewrites a live gateway's configuration; somebody runs it, and it is
logged). ``attach`` is what that command does — ``backend/scripts/attach_policy_interceptor.py``,
which ``lpcoa-deploy up`` / ``upgrade`` run as a step. The hub's part:

* ``status`` — whether a person's token travels on a gateway right now (``sealed``: the
  interceptor is verified attached; ``none``: it is not, no token is sent and nobody
  reads data there), for the console to tell an administrator;
* ``keeps_interceptor`` — detaching a policy engine does not take the interceptor off a
  gateway that has the COA target (``policy_engines.detach``).

Nothing here reads a key or a token.
"""

from __future__ import annotations

import logging
import re
import urllib.parse
from collections.abc import Callable
from typing import Any

from botocore.exceptions import ClientError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import AppError
from app.services import coa_data_seal, gateway_log_delivery

logger = logging.getLogger("launchpad.policy")

PATH_SEALED = "sealed"
PATH_NONE = "none"
CODE_NOT_READY = "gateway.coa_interceptor_not_ready"


def target_name() -> str:
    """The Gateway target that fronts COA's dedicated MCP service ('' = none configured)."""
    return str(get_settings().coa_gateway_target or "")


def status(db: Session, gateway_id: str, *,
           facts: dict[str, Any] | None = None) -> dict[str, Any]:
    """What the console shows an administrator about a gateway's data tools: the COA
    target's name, whether the interceptor is verified attached (the hub's ledger — what
    decides the path), and the path a person's token takes there. From the ledger and the
    settings alone; with ``facts`` (a gateway the caller has just read) one
    ``ListGatewayTargets`` adds ``has_target`` — ``None`` when it cannot be told —,
    ``target_problem`` — a target carries the data service's name and is not it
    (``target_problem``; then ``has_target`` is false) —, ``needs_attach``: the gateway
    has the COA target and no interceptor, so no person's token is sent (``none``) and
    nobody reads data through it — and, on a gateway that has the target,
    ``application_logs``: whether AgentCore delivers application logs for the gateway or the
    data service's runtime (``on`` | ``off`` | ``unknown``; coa-delegation.md §7), which
    records every data call's request with the person's token in it."""
    from app.services import policy_gateway_state

    switch = bool(get_settings().policy_gateway_interceptor)
    attached = switch and policy_gateway_state.gateway_interceptor_attached(db, gateway_id)
    out: dict[str, Any] = {"target": target_name() or None, "interceptor_attached": attached,
                           "path": PATH_SEALED if attached else PATH_NONE,
                           # amendment 20: is the token encrypted for the data service
                           # before it is sealed for this gateway (a key is recorded)?
                           "sealed_for_data_service": bool(
                               attached and policy_gateway_state.data_key(db, gateway_id))}
    if facts is None:
        return out
    has_target: bool | None = None
    problem: str | None = None
    if not target_name():
        has_target = False
    elif switch:
        try:
            detail, problem = coa_target(facts)
            has_target = detail is not None and problem is None
        except Exception as exc:  # noqa: BLE001 — a display field: unknown, not an error
            logger.info("policy: the targets of gateway %s cannot be listed (%s)",
                        gateway_id, type(exc).__name__)
    out |= {"has_target": has_target, "target_problem": problem,
            "needs_attach": bool(has_target) and not attached}
    if has_target:
        # a person's token travels here: is AgentCore recording the requests it is on?
        out["application_logs"] = gateway_log_delivery.summary(application_logs(facts, detail))
    return out


PROBLEM_NOT_MCP = "not_an_mcp_server_target"
PROBLEM_CREDENTIAL = "not_called_as_the_gateway_role"
PROBLEM_ENDPOINT = "endpoint_is_not_a_runtime_of_this_account"
PROBLEM_RUNTIME = "endpoint_is_not_the_data_services_runtime"
_RUNTIME_PATH = re.compile(r"/runtimes/([^/]+)/invocations\Z")


def runtime_arn_of(endpoint: Any, ctx: Any) -> str | None:
    """The AgentCore Runtime an MCP-server target's endpoint invokes — when the address is
    this region's Runtime data plane and the runtime belongs to this account; else ``None``.
    (The wiring tool writes ``https://bedrock-agentcore.<region>.<suffix>/runtimes/<quoted
    ARN>/invocations?qualifier=DEFAULT``.)"""
    if not isinstance(endpoint, str):
        return None
    parsed = urllib.parse.urlsplit(endpoint)
    host = f"bedrock-agentcore.{ctx.region}.{ctx.dns_suffix}"
    match = _RUNTIME_PATH.match(parsed.path or "")
    if parsed.scheme != "https" or parsed.netloc != host or match is None:
        return None
    arn = urllib.parse.unquote(match.group(1))
    prefix = ctx.arn("bedrock-agentcore", "runtime/")
    return arn if arn.startswith(prefix) and len(arn) > len(prefix) else None


def target_problem(detail: dict[str, Any], ctx: Any, *, runtime_arn: str = "") -> str | None:
    """Why a gateway target that carries the COA target's NAME is not this environment's
    data service — or ``None``. The name is what the hub and the
    interceptor go by, so what is behind it is checked wherever somebody looks: an MCP-server
    target, called as the gateway's own IAM role (never with a stored credential of
    somebody's), whose endpoint is an AgentCore Runtime of this account and region — and,
    where the caller knows it (the deployment tool does), exactly ``runtime_arn``."""
    server = ((detail.get("targetConfiguration") or {}).get("mcp") or {}).get("mcpServer")
    if not isinstance(server, dict):
        return PROBLEM_NOT_MCP
    kinds = [config.get("credentialProviderType")
             for config in detail.get("credentialProviderConfigurations") or []]
    if kinds != ["GATEWAY_IAM_ROLE"]:
        return PROBLEM_CREDENTIAL
    found = runtime_arn_of(server.get("endpoint"), ctx)
    if found is None:
        return PROBLEM_ENDPOINT
    if runtime_arn and found != runtime_arn:
        return PROBLEM_RUNTIME
    return None


def coa_target(facts: dict[str, Any], *,
               runtime_arn: str = "") -> tuple[dict[str, Any] | None, str | None]:
    """``(the live target that carries the COA target's name, why it is not the data
    service)`` — ``(None, None)`` when the gateway has no target of that name (one
    ``ListGatewayTargets`` and one ``GetGatewayTarget``)."""
    from app.services.agentcore.client import control_client
    from app.services.agentcore.gateway import get_gateway_target, list_gateway_targets

    name = target_name()
    if not name:
        return None, None
    control, gateway_id = control_client(facts["context"]), str(facts["gateway_id"])
    for target in list_gateway_targets(control, gateway_id):
        if str(target.get("name") or "") == name:
            detail = get_gateway_target(control, gateway_id, str(target.get("targetId") or ""))
            return detail, target_problem(detail, facts["context"], runtime_arn=runtime_arn)
    return None, None


def application_logs(facts: dict[str, Any],
                     target: dict[str, Any] | None = None) -> dict[str, Any]:
    """Whether AgentCore delivers application logs for a resource a person's data token
    passes through on this gateway (``gateway_log_delivery.read``): the gateway itself and,
    where ``target`` — the data target's detail — names it, the data service's runtime."""
    resources = {gateway_log_delivery.GATEWAY: str(facts.get("gateway_arn") or "")}
    server = (((target or {}).get("targetConfiguration") or {}).get("mcp") or {}).get(
        "mcpServer")
    runtime = runtime_arn_of((server or {}).get("endpoint"), facts["context"]) \
        if isinstance(server, dict) else None
    if runtime:
        resources[gateway_log_delivery.DATA_RUNTIME] = runtime
    return gateway_log_delivery.read(facts["context"], resources)


def has_coa_target(facts: dict[str, Any]) -> bool:
    """Whether the live gateway has the data service's target: a target of the configured
    name that IS the data service (``target_problem``). A target that only carries the name
    is not one — it is logged for an administrator and treated as absent."""
    detail, problem = coa_target(facts)
    if detail is not None and problem is not None:
        logger.warning("policy: gateway %s has a target named %r that is not this "
                       "environment's data service (%s) — it is not treated as the data "
                       "target; an administrator should look at it",
                       facts.get("gateway_id"), target_name(), problem)
    return detail is not None and problem is None


def keeps_interceptor(facts: dict[str, Any]) -> bool:
    """Asked when a policy engine is detached from a gateway: the interceptor stays where
    the COA target is — taking it off would stop every person's data call there (the token
    is sealed for the interceptor and sent no other way). A gateway whose
    targets cannot be listed keeps it too: the cautious reading."""
    try:
        return has_coa_target(facts)
    except Exception as exc:  # noqa: BLE001 — cannot tell: keep
        logger.warning("policy: the targets of gateway %s cannot be listed (%s) — its "
                       "interceptor is kept", facts.get("gateway_id"), type(exc).__name__)
        return bool(target_name())


def attach(db: Session, workspace_id: str, gateway_id: str, *, apply: bool,
           operator: str | None = None, data_key: str | None = None,
           log: Callable[[str], None] = print) -> dict[str, Any]:
    """The explicit step: everything the interceptor needs to decide and to open a sealed
    token on ``gateway_id`` — with or without a policy engine — and then the attachment.

    In order, each idempotent: the gateway's first seal key; its engine key object (the
    function reads one at load); the gateway role's grant to invoke the function; the
    gateway bundle (public keys, role map, ``attachment`` as the ledger has it — ``null``
    without an engine — and the seal key ids), which must be LIVE before the function is
    in the request path (without one it denies every call, ``bundle_unavailable``); then
    ``UpdateGateway`` with the read-back of ``gateway_bootstrap.set_interceptor``, and the
    verified state in the ledger — from which moment the hub seals (``coa_seal.for_workspace``).

    ``apply=False`` changes nothing and reports what would be done.

    ``data_key`` — the ARN of the data service's KMS key (amendment 20): it is probed (one
    ``kms:Encrypt`` of random bytes whose answer must name that key) and, on ``apply``,
    recorded for the gateway BEFORE the ledger says attached, so the first token the hub
    seals for this gateway is already encrypted for the data service. A key that is not a
    key ARN of this environment, or that does not answer, stops the step before anything
    is changed. Without the option a key recorded earlier stays as it is — attaching again
    never takes a gateway back to sealing the clear token (``forget_data_key`` does).

    Refused, dry run included, while AgentCore delivers application logs for the gateway or
    the data service's runtime: each data call's request would be recorded with the
    person's token in it (coa-delegation.md §7). A state that cannot be read does not stop
    the step — it is said, as not confirmed."""
    from app.services import (
        coa_seal,
        gateway_bootstrap,
        policy_engines,
        policy_gateway_publish,
        policy_gateway_state,
    )
    from app.services.agentcore.client import control_client

    if not get_settings().policy_gateway_interceptor:
        raise AppError(CODE_NOT_READY, "the policy interceptor is switched off "
                       "(policy_gateway_interceptor) — nothing to attach", status_code=409)
    if not policy_gateway_publish.configured():
        raise AppError(CODE_NOT_READY, "the gateway bundle cannot be written: "
                       "policy_engine_endpoints / policy_hub_role_arn are not set",
                       status_code=409)
    facts = policy_engines.checked_gateway(db, gateway_id, workspace_id)
    function_arn = str(facts.get("interceptor_function_arn") or "")
    ctx, bucket = facts["context"], str(facts.get("artifacts_bucket") or "")
    if not function_arn or not bucket:
        raise AppError(CODE_NOT_READY, "the policy-interceptor bootstrap stage has not run "
                       "for this environment (no function / no artifacts bucket)",
                       status_code=409)
    try:
        target = coa_target(facts)[0]
    except Exception:  # noqa: BLE001 — not wired yet, or not listable: the gateway alone
        target = None
    logs = application_logs(facts, target)
    if logs["state"] == gateway_log_delivery.ON:
        # attaching is what puts a person's token on this gateway's calls: not onto a
        # gateway whose requests AgentCore records — in a dry run either, so that the
        # operator reads it before the step that changes something
        raise AppError(CODE_NOT_READY, gateway_log_delivery.finding(logs)
                       + " — this step changed nothing",
                       {"gateway_id": gateway_id}, status_code=409)
    if logs["state"] == gateway_log_delivery.UNKNOWN:
        log(f"coa-interceptor: gateway {gateway_id} — "
            + gateway_log_delivery.unconfirmed(logs))
    recorded = policy_gateway_state.data_key(db, gateway_id)
    wanted = data_key or recorded
    if data_key is not None:
        problem = coa_data_seal.key_problem(data_key, ctx)
        if problem is not None:
            raise AppError(CODE_NOT_READY, f"the data service's key is {problem} — this "
                           "step changed nothing", {"gateway_id": gateway_id}, status_code=409)
    if wanted:
        # before anything is changed: can this host encrypt under it, and is it that key?
        try:
            coa_data_seal.probe(wanted)
        except coa_data_seal.SealFailed as failed:
            raise AppError(
                CODE_NOT_READY,
                f"this host cannot encrypt under the data service's key "
                f"{coa_data_seal.shown(wanted)} ({failed.code}) — a person's token could not "
                "be sealed for the data service; this step changed nothing",
                {"gateway_id": gateway_id}, status_code=409) from None
    report: dict[str, Any] = {
        "gateway_id": gateway_id, "function_arn": function_arn, "apply": apply,
        "application_logs": logs,
        "data_key": {"recorded": coa_data_seal.shown(recorded) if recorded else None,
                     "given": coa_data_seal.shown(data_key) if data_key else None,
                     "probe": "ok" if wanted else None},
        "seal_keys": len(coa_seal.list_keys(ctx, bucket, gateway_id, fresh=True)),
        "live_attached": bool(facts.get("live_attached")),
        "ledger_attached": policy_gateway_state.gateway_interceptor_attached(db, gateway_id),
        "policy_engine": getattr(policy_engines.attachment_of(db, gateway_id), "engine_id",
                                 None),
    }
    if not apply:
        plan = gateway_bootstrap.set_interceptor(
            control_client(ctx), gateway_id, function_arn, attach=True, apply=False)
        return report | {"action": plan.get("action"),
                         "would": ["seal key" if not report["seal_keys"] else None,
                                   "gateway bundle", plan.get("action"),
                                   "record the data service's key"
                                   if data_key and data_key != recorded else None]}
    try:
        if coa_seal.ensure(ctx, bucket, gateway_id):
            log(f"coa-interceptor: gateway {gateway_id} — first seal key created")
    except ClientError as exc:
        raise AppError(CODE_NOT_READY,
                       "the gateway's seal key could not be read or created "
                       f"({exc.response.get('Error', {}).get('Code')}) — the interceptor is "
                       "NOT attached", {"gateway_id": gateway_id}, status_code=409) from None
    policy_engines._ensure_engine_key(facts)
    policy_engines._grant_gateway_invoke(facts)
    written = policy_gateway_publish.publish_gateway(
        db, gateway_id, trigger="coa.interceptor", operator=operator,
        workspace_id=workspace_id)
    if written is None:
        raise AppError("policy.bundle_write_failed",
                       "the gateway bundle could not be written — the interceptor is NOT "
                       "attached (it would deny every call without one); see the journal",
                       {"gateway_id": gateway_id}, status_code=409)
    log(f"coa-interceptor: gateway {gateway_id} — bundle v{written['version']} live "
        f"(policy engine: {report['policy_engine'] or 'none'})")

    if data_key and policy_gateway_state.record_data_key(db, gateway_id, data_key):
        # first, so that no token is sealed for this gateway without it
        log(f"coa-interceptor: gateway {gateway_id} — the data service's key "
            f"{coa_data_seal.shown(data_key)} recorded"
            + (f" (it was {coa_data_seal.shown(recorded)})" if recorded else "")
            + "; a person's COA token is encrypted for the data service from now on")
        _journal_data_key(db, workspace_id, gateway_id, "recorded", data_key, operator)

    def record(attached: bool) -> None:
        if attached:
            policy_gateway_state.record_attach(db, gateway_id, function_arn)
        else:
            policy_gateway_state.record_detach(db, gateway_id)

    outcome = gateway_bootstrap.set_interceptor(
        control_client(ctx), gateway_id, function_arn, attach=True, apply=True, record=record)
    db.commit()
    log(f"coa-interceptor: gateway {gateway_id} — interceptor {outcome.get('action')}; "
        "a person's COA token is sealed for it from now on")
    report["data_key"]["recorded"] = (
        coa_data_seal.shown(wanted) if wanted and (data_key or recorded) else None)
    return report | {"action": outcome.get("action"), "bundle_version": written["version"],
                     "after": outcome.get("after"),
                     "unchanged_fields_verified": outcome.get("unchanged_fields_verified")}


def forget_data_key(db: Session, workspace_id: str, gateway_id: str, *, apply: bool,
                    operator: str | None = None, logs_checked: bool = False,
                    log: Callable[[str], None] = print) -> dict[str, Any]:
    """The one way a gateway goes back to having the CLEAR token sealed for it (as before
    1.0.11): for an operator who is about to take the data service back to a release that
    opens no envelope. Never a side effect of attaching, detaching or a restart: an explicit
    command, journalled with who ran it. ``apply=False`` reports and changes nothing.

    The key is forgotten for the ENVIRONMENT: also on every other row of the ledger that
    holds one (``others`` — a gateway that was replaced leaves its row). While any row holds
    a key the hub seals no clear token for any gateway (``coa_seal.for_workspace``), so
    forgetting this gateway's alone would leave it refused, not back in the clear.

    Refused, dry run included, while AgentCore delivers application logs for the gateway or
    the data service's runtime — and when that state cannot be read: a read that failed is
    not "no delivery", and this is the step that puts the clear token where a delivery
    would record it. ``logs_checked`` is the operator's word that they looked themselves
    and nothing is delivered; it counts only where the state could not be read (never
    against a delivery that was), and it is said in the output and in the journal."""
    from app.services import policy_engines, policy_gateway_state

    facts = policy_engines.checked_gateway(db, gateway_id, workspace_id, mutation=apply)
    recorded = policy_gateway_state.data_key(db, gateway_id)
    others = [other for other in policy_gateway_state.gateways_with_data_key(db)
              if other != gateway_id]
    held = bool(recorded or others)
    logs: dict[str, Any] | None = None
    on_word = False
    if held:
        # this is the one command that puts the CLEAR token back on the way: not while
        # AgentCore records the gateway's or the data service runtime's requests - the
        # refusal of the attach step, for the same reason, in a dry run too
        try:
            target = coa_target(facts)[0]
        except Exception:  # noqa: BLE001 — not wired, or not listable: the gateway alone
            target = None
        logs = application_logs(facts, target)
        if logs["state"] == gateway_log_delivery.ON:
            raise AppError(CODE_NOT_READY, gateway_log_delivery.finding(logs)
                           + " — forgetting the key would put the clear token into those "
                           "records again: remove the delivery first; this step changed "
                           "nothing", {"gateway_id": gateway_id}, status_code=409)
        if logs["state"] == gateway_log_delivery.UNKNOWN:
            if not logs_checked:
                raise AppError(CODE_NOT_READY, gateway_log_delivery.unconfirmed(logs)
                               + ". Forgetting the key puts the clear token on the way "
                               "again, and a delivery would record it: this step changed "
                               "nothing. When you have looked and nothing is delivered, "
                               "run the same command with --application-logs-checked",
                               {"gateway_id": gateway_id}, status_code=409)
            on_word = True
            log(f"coa-interceptor: gateway {gateway_id} — "
                + gateway_log_delivery.unconfirmed(logs)
                + ". Going on because the operator says they looked and nothing is "
                "delivered (--application-logs-checked)")
    report = {"gateway_id": gateway_id, "apply": apply,
              "data_key": coa_data_seal.shown(recorded) if recorded else None,
              "others": others,
              "application_logs": None if logs is None else {
                  "state": logs["state"], "taken_on_the_operators_word": on_word},
              "action": "none" if not held else "forgotten" if apply else "would_forget"}
    if held and apply:
        note = ({"application_logs": "not confirmed; the operator says none is delivered"}
                if on_word else None)
        for holder in ([gateway_id] if recorded else []) + others:
            was = policy_gateway_state.forget_data_key(db, holder)
            _journal_data_key(db, workspace_id, holder, "forgotten", was, operator, note)
        log(f"coa-interceptor: gateway {gateway_id} — the data service's key "
            f"{coa_data_seal.shown(recorded) if recorded else '(none of its own)'} FORGOTTEN"
            + (f", and the one recorded for {', '.join(others)}" if others else "")
            + ": from now on a person's COA token "
            "is sealed for the gateway only and reaches the data service in the clear. "
            "Where AgentCore records requests, it records that token")
    return report


def verify(db: Session, workspace_id: str, gateway_id: str, *,
           runtime_arn: str = "", require_data_key: bool = False,
           expected_data_key: str | None = None) -> dict[str, Any]:
    """Read-only: is the sealed path of this gateway whole? "Attached" alone does not say so:
    the function may still run an earlier release's code, may not know which
    target is the data service, the live bundle may not name the key the hub seals with —
    each of which leaves every person's data call refused while the gateway reads
    "attached". ``problems`` is empty only when all of this holds:

    * the live gateway carries this environment's interceptor and the hub's ledger says so;
    * the function's code is THIS release's (the digest the bootstrap stage stamps on it),
      its last update succeeded, and it is configured for this gateway and for the
      configured data target's name;
    * the hub can seal for the gateway now — a seal key exists and the live bundle names it;
    * the gateway HAS a target of the data service's name, and it is the data service
      (``target_problem``; with ``runtime_arn`` — the deployment tool knows it — exactly
      that runtime). No such target is a finding too: the hub then seals for nothing;
    * AgentCore delivers no application logs for the gateway or for the data service's
      runtime — a delivery records each data call's request with the person's token in it
      (coa-delegation.md §7). When the deliveries cannot be read that is no finding: it is
      listed under ``unconfirmed``, which never means "none".

    * the token is encrypted for the data service (amendment 20): where a key is recorded
      for the gateway, this host can encrypt under it now and KMS answers for that very key
      (a finding otherwise — every data call would be refused, ``seal_unavailable``). No key
      recorded is a finding only with ``require_data_key`` — what an upgrade's and an
      installation's check pass; without it the report says ``sealed_for_data_service:
      false`` and a line under ``unsealed``, because a release before 1.0.11 recorded none.
      With ``expected_data_key`` — the ARN the data service's stack names, which the
      deployment tool reads from its parameter — the recorded key must be exactly that
      one (and a missing key is a finding): a hub that encrypts under another key reads
      no data, because the data service opens only what its own key made.

    Nothing is changed, and nothing of a key or a token is read into the answer."""
    from app.policy.interceptor.core import COA_TARGET_ENV
    from app.services import coa_seal, policy_engines, policy_gateway_state, policy_interceptor

    problems: list[str] = []
    facts = policy_engines.checked_gateway(db, gateway_id, workspace_id, mutation=False)
    if expected_data_key is not None:
        refused = coa_data_seal.key_problem(expected_data_key, facts["context"])
        if refused is not None:
            raise AppError(CODE_NOT_READY, f"the key to compare with is {refused}",
                           {"gateway_id": gateway_id}, status_code=409)
        require_data_key = True
    ctx, bucket = facts["context"], str(facts.get("artifacts_bucket") or "")
    function_arn = str(facts.get("interceptor_function_arn") or "")
    out: dict[str, Any] = {
        "gateway_id": gateway_id, "function_arn": function_arn,
        "live_attached": bool(facts.get("live_attached")),
        "ledger_attached": policy_gateway_state.gateway_interceptor_attached(db, gateway_id),
    }
    if not get_settings().policy_gateway_interceptor:
        problems.append("the policy interceptor is switched off on this host "
                        "(policy_gateway_interceptor)")
    if not out["live_attached"]:
        problems.append("the live gateway does not carry this environment's interceptor")
    if not out["ledger_attached"]:
        problems.append("the hub's ledger does not say the interceptor is attached — the "
                        "hub would not seal for this gateway")

    # the function: this release's code, configured for this gateway and the data target
    wanted_digest = policy_interceptor.source_digest(policy_interceptor.requirements())
    function: dict[str, Any] = {"digest_wanted": wanted_digest}
    try:
        current = ctx.client("lambda").get_function_configuration(
            FunctionName=function_arn or policy_interceptor.function_name())
    except Exception as exc:  # noqa: BLE001 — unreadable is a finding, not a crash
        problems.append(f"the interceptor function cannot be read ({type(exc).__name__})")
    else:
        variables = (current.get("Environment") or {}).get("Variables") or {}
        function |= {"digest": variables.get(policy_interceptor.DIGEST_ENV),
                     "coa_target": variables.get(COA_TARGET_ENV),
                     "gateway_id": variables.get("LAUNCHPAD_POLICY_GATEWAY_ID"),
                     "last_update": current.get("LastUpdateStatus")}
        if function["digest"] != wanted_digest:
            problems.append(
                "the interceptor function does not run this release's code (its digest is "
                f"{str(function['digest'])[:12] or 'absent'}, this release's is "
                f"{wanted_digest[:12]}) — it would not open a sealed token; run the "
                "policy-interceptor bootstrap stage (host-update.sh) and check again")
        if current.get("LastUpdateStatus") not in (None, "Successful"):
            problems.append("the interceptor function's last update is "
                            f"{current.get('LastUpdateStatus')!r}, not Successful")
        if not target_name() or function["coa_target"] != target_name():
            problems.append(
                f"the interceptor function is configured for the data target "
                f"{function['coa_target']!r}; this environment's is {target_name()!r} — it "
                "would put no person's token on a data call; run the policy-interceptor "
                "bootstrap stage")
        if function["gateway_id"] != gateway_id:
            problems.append("the interceptor function reads the bundle of gateway "
                            f"{function['gateway_id']!r}, not of {gateway_id!r}")
    out["function"] = function

    # the seal: a key, and a live bundle that names it
    seal: dict[str, Any] = {"sealing_key": None}
    try:
        coa_seal.reset_cache()
        seal["keys"] = len(coa_seal.list_keys(ctx, bucket, gateway_id, fresh=True))
        seal["sealing_key"] = coa_seal.key_for_sealing(ctx, bucket, gateway_id)[0]
        seal["published"] = sorted(coa_seal.published_kids(ctx, bucket, gateway_id))
    except coa_seal.SealUnavailable as exc:
        problems.append(
            f"the hub cannot seal a person's token for this gateway ({exc.code}): "
            + {"seal_key_missing": "the gateway has no seal key",
               "seal_bundle_unreadable": "there is no live gateway bundle to name a key",
               "seal_key_unpublished": "the live gateway bundle names none of the gateway's "
                                       "seal keys"}.get(exc.code, "the seal key cannot be read")
            + " — run the attach step again (it makes the key and writes the bundle)")
    except Exception as exc:  # noqa: BLE001
        problems.append(f"the gateway's seal keys cannot be listed ({type(exc).__name__})")
    out["seal"] = seal

    # the data target: the name, and what is behind it
    target: dict[str, Any] = {"name": target_name() or None, "present": None, "problem": None}
    detail: dict[str, Any] | None = None
    try:
        detail, problem = coa_target(facts, runtime_arn=runtime_arn)
    except Exception as exc:  # noqa: BLE001
        problems.append(f"the gateway's targets cannot be listed ({type(exc).__name__})")
    else:
        target |= {"present": detail is not None, "problem": problem}
        if detail is None:
            # no target of that name: the hub treats no tool as a data tool and seals for
            # nothing — everybody's data call fails while everything else reads "attached"
            #
            problems.append(
                f"the gateway has no target named {target_name()!r} — the hub knows the "
                "data service by that name, so nothing is sealed and nobody reads data: "
                "wire it (coa-wiring create-target), or, if it is wired under another "
                "name, set coa_gateway_target to that name and run the policy-interceptor "
                "bootstrap stage" if target_name() else
                "no data target is configured on this host (coa_gateway_target is empty)")
        if problem is not None:
            problems.append(
                f"the gateway has a target named {target_name()!r} that is not this "
                f"environment's data service ({problem}) — every person's data token would "
                "go to it; find out where it came from before anything else")
    out["data_target"] = target

    # what records the request the token is on
    unconfirmed: list[str] = []
    logs = application_logs(facts, detail)
    if logs["state"] == gateway_log_delivery.ON:
        problems.append(gateway_log_delivery.finding(logs))
    elif logs["state"] == gateway_log_delivery.UNKNOWN:
        unconfirmed.append(gateway_log_delivery.unconfirmed(logs))
    out["application_logs"] = logs

    # the layer under the seal: is the token encrypted for the data service?
    unsealed: list[str] = []
    recorded = policy_gateway_state.data_key(db, gateway_id)
    data_token: dict[str, Any] = {
        "key": coa_data_seal.shown(recorded) if recorded else None,
        "sealed_for_data_service": bool(recorded), "probe": None}
    if recorded:
        try:
            coa_data_seal.probe(recorded)
            data_token["probe"] = "ok"
        except coa_data_seal.SealFailed as failed:
            data_token["probe"] = failed.code
            problems.append(
                "this host cannot encrypt a person's token under the data service's key "
                f"{coa_data_seal.shown(recorded)} ({failed.code}) — every data call is "
                "refused (seal_unavailable) until it can: the key's state and policy, this "
                "host's role (its kms:Encrypt statement), the network to KMS")
    elif elsewhere := policy_gateway_state.gateways_with_data_key(db):
        # the environment encrypts for the data service and this gateway has no key: the
        # hub seals NOTHING for it (never the clear token) — a finding whatever was asked
        data_token["required"] = True
        problems.append(
            "no key of the data service is recorded for this gateway, while one is for "
            f"{', '.join(elsewhere)}: this environment encrypts a person's token for the "
            "data service, so the hub seals nothing for this gateway and every data call "
            "is refused (seal_unavailable) — attach with --coa-user-token-key <the key's ARN>")
    else:
        line = ("no key of the data service is recorded for this gateway: a person's token "
                "is sealed for the gateway only and reaches the data service in the clear "
                "— attach with --coa-user-token-key <the key's ARN>")
        (problems if require_data_key else unsealed).append(line)
    if expected_data_key is not None:
        data_token["matches_given"] = recorded == expected_data_key
        if recorded and recorded != expected_data_key:
            problems.append(
                f"the key recorded for this gateway ({coa_data_seal.shown(recorded)}) is "
                "not the one the data service's stack names "
                f"({coa_data_seal.shown(expected_data_key)}): the data service opens only "
                "what its own key made, so nobody reads data through this gateway — attach "
                "again with --coa-user-token-key <that key's ARN>")
    out["data_token"] = data_token
    return out | {"problems": problems, "unconfirmed": unconfirmed, "unsealed": unsealed,
                  "ok": not problems}


def _journal_data_key(db: Session, workspace_id: str, gateway_id: str, what: str,
                      key_arn: str, operator: str | None,
                      note: dict[str, str] | None = None) -> None:
    """One line in the policy journal for a change of the gateway's data-service key — the
    key's ARN (not a secret), who, what, and ``note`` (what the step went on without having
    confirmed). A failure to write it does not undo the change: the command's own output
    and the host's log say it too."""
    try:
        from app.models.policy import PolicyChange

        db.add(PolicyChange(
            workspace_id=workspace_id, operation=f"coa.data_key.{what}", operator=operator,
            before={"gateway_id": gateway_id,
                    "data_key_arn": key_arn if what == "forgotten" else None},
            after={"gateway_id": gateway_id,
                   "data_key_arn": None if what == "forgotten" else key_arn}
            | (note or {})))
        db.commit()
    except Exception as exc:  # noqa: BLE001
        logger.warning("coa-interceptor: gateway %s — the data service's key was %s; the "
                       "journal line could not be written (%s)", gateway_id, what,
                       type(exc).__name__)
