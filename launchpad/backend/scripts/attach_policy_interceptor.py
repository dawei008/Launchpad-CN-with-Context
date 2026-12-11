#!/usr/bin/env python
"""Attach (or detach) the gateway interceptor Lambda — the function that decides tool calls
where a policy engine is attached and (contract amendment 18) puts a person's COA
token on a call of the COA target.

    cd backend && uv run python scripts/attach_policy_interceptor.py                 # dry run
    cd backend && uv run python scripts/attach_policy_interceptor.py --apply         # attach
    cd backend && uv run python scripts/attach_policy_interceptor.py --detach --apply
    cd backend && uv run python scripts/attach_policy_interceptor.py --verify        # read-only
    cd backend && uv run python scripts/attach_policy_interceptor.py --apply \
        --coa-user-token-key <key ARN>
    cd backend && uv run python scripts/attach_policy_interceptor.py --forget-data-key --apply
    cd backend && uv run python scripts/attach_policy_interceptor.py --forget-data-key --apply \
        --application-logs-checked

**Attach** is the whole step a gateway needs, with or without a policy engine
(``coa_gateway_identity.attach``), each part idempotent: the gateway's first seal key, the
engine key object, the gateway role's grant to invoke the function, the gateway bundle
written and live, then the ``UpdateGateway`` — and only after its read-back the hub's
ledger says "attached", from which moment the hub seals a person's COA token for this
gateway instead of handing it to the runtime. ``lpcoa-deploy up`` / ``upgrade`` run it as
a step; the hub itself never attaches on its own.

Attaching is an ``UpdateGateway`` on a live resource: run ``--apply``
ONLY with the operator's explicit go at that moment. The update
carries every field ``GetGateway`` reports and changes only ``interceptorConfigurations``,
then reads the gateway back and exits 1 if anything else changed
(``gateway_bootstrap.set_interceptor``). Attach refuses a gateway still on
``exceptionLevel: DEBUG`` and a slot held by another interceptor.

**Verify** (read-only, exit 1 on a finding) asks whether the sealed path is whole, which
"attached" alone does not say: the function runs THIS release's code and is configured for
this gateway and the data target's name; the hub can seal — a seal key exists and the live
gateway bundle names it; a target that carries the data service's name is the data service
(``--coa-runtime-arn`` names the exact runtime, when the caller knows it); AgentCore
delivers no application logs for the gateway or the data service's runtime — such a
delivery records every data call's request with the asking person's token in it. A state
that cannot be read is printed as ``NOT CONFIRMED`` and is not a finding. Attach refuses
the same delivery.

**The data service's key** (``--coa-user-token-key``, contract amendment 20): the ARN of
the KMS key the data service decrypts with. Attach probes it — one ``kms:Encrypt`` of
random bytes, whose answer must name that very key — and records it for the gateway before
the ledger says "attached"; from then on a person's COA token is encrypted for the data
service before it is sealed for the gateway, and what the interceptor carries, and what
AgentCore may record of the request, is ciphertext. An ARN only: an alias can be pointed at
another key. Attaching again without the option keeps the recorded key; a key that does
not answer stops the step before anything is changed. ``--verify`` probes the recorded key
(a finding when it does not answer) and, with ``--require-data-key``, counts "no key
recorded" as a finding too — what an installation's and an upgrade's check pass.
``--forget-data-key`` is the one way back to sealing the clear token (for an operator about
to take the data service back to a release that opens no envelope): a dry run unless
``--apply``, journalled, and never a side effect of anything else. It forgets the key for
the environment — on every row of the ledger that holds one: while any gateway has a key
recorded, the hub seals nothing for a gateway without one. It is refused while AgentCore
delivers the application logs (they would record the clear token again), and when that
cannot be read: ``--application-logs-checked`` is the operator's word that they looked
themselves and nothing is delivered. It counts only where the state could not be read —
never against a delivery that was — and goes into the output and the journal.

**Detach** takes the function out of the request path and clears the ledger: from then on
no person's COA token is sent at all — every agent's data call is refused by COA with the
reason ``interceptor_missing``, and a replay of a data agent is refused — until it is
attached again. It is for taking a broken function out of the way, not a routine step.

Target: this host's platform gateway (``gateway_name()``), nothing else. The function is the
``policy-interceptor`` stage's (``policy_interceptor_function_arn`` in the resource map);
``--function-arn`` names another one for ``--detach`` only. Removal order: always
``--detach`` before the function is ever deleted.
"""

import argparse
import json
import re
import sys

from app.services import gateway_bootstrap as gb
from app.services.agentcore.client import control_client

_PLATFORM_GATEWAY = re.compile(r"^launchpad-gw(-[a-z0-9]+)?$")
_FUNCTION = re.compile(r"^arn:aws[a-z-]*:lambda:[a-z0-9-]+:\d{12}:function:"
                       r"launchpad-policy-interceptor(-[a-z0-9]+)?$")


def target_allowed(name: str) -> bool:
    return bool(_PLATFORM_GATEWAY.match(name or ""))


def _gateway_id(control, name: str) -> str:
    matches, token = [], None
    while True:
        page = control.list_gateways(maxResults=100, **({"nextToken": token} if token else {}))
        matches += [g for g in page.get("items", []) if g.get("name") == name]
        token = page.get("nextToken")
        if not token:
            break
    if len(matches) != 1:
        raise SystemExit(f"expected exactly one gateway named {name!r}, found {len(matches)}")
    return matches[0]["gatewayId"]


def _recorder(gateway_id: str, function_arn: str):
    """Persist the verified attach state in the hub ledger (``policy_gateway_state``) — the
    state the hub reads before it seals a person's COA token for this gateway (``coa_seal``)."""
    def record(attached: bool) -> None:
        from app.core.db import SessionLocal, engine
        from app.models.policy import PolicyGatewayAttachment
        from app.services import policy_gateway_state

        # only this table (the running service owns every other migration)
        PolicyGatewayAttachment.__table__.create(bind=engine, checkfirst=True)
        with SessionLocal() as db:
            if attached:
                policy_gateway_state.record_attach(db, gateway_id, function_arn)
            else:
                policy_gateway_state.record_detach(db, gateway_id)
    return record


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--apply", action="store_true", help="perform the update (default: dry run)")
    ap.add_argument("--detach", action="store_true", help="remove the interceptor instead")
    ap.add_argument("--verify", action="store_true",
                    help="read-only: is the sealed path whole? exit 1 on a finding")
    ap.add_argument("--coa-runtime-arn", default=None,
                    help="with --verify: the data service's runtime the target must point at")
    ap.add_argument("--coa-user-token-key", default=None,
                    help="attach: the ARN of the data service's KMS key; probed, then recorded "
                         "for the gateway")
    ap.add_argument("--require-data-key", action="store_true",
                    help="with --verify: no data-service key recorded is a finding")
    ap.add_argument("--forget-data-key", action="store_true",
                    help="clear the data-service key of this gateway and of every other row "
                         "of the ledger that holds one (dry run unless --apply)")
    ap.add_argument("--application-logs-checked", action="store_true",
                    help="with --forget-data-key, where the application logs' state cannot "
                         "be read: you looked yourself and nothing is delivered")
    ap.add_argument("--function-arn", help="default: the policy-interceptor stage's function")
    args = ap.parse_args(argv)
    if args.coa_runtime_arn is not None and not args.coa_runtime_arn.strip():
        # an empty value would silently mean "do not compare the exact runtime"
        print("refused: --coa-runtime-arn is empty — name the runtime, or leave the option "
              "out", file=sys.stderr)
        return 2
    if args.coa_user_token_key is not None and not args.coa_user_token_key.strip():
        # an empty value would silently mean "record no key"
        print("refused: --coa-user-token-key is empty — name the key's ARN, or leave the "
              "option out", file=sys.stderr)
        return 2
    if args.coa_user_token_key is not None and (args.detach or args.forget_data_key):
        print("refused: --coa-user-token-key goes with attaching (a dry run or --apply) "
              "or with --verify (the recorded key must be this one)", file=sys.stderr)
        return 2
    if args.require_data_key and not args.verify:
        print("refused: --require-data-key goes with --verify", file=sys.stderr)
        return 2
    if args.forget_data_key and (args.detach or args.verify):
        print("refused: --forget-data-key is a step of its own (a dry run, or with --apply)",
              file=sys.stderr)
        return 2
    if args.application_logs_checked and not args.forget_data_key:
        print("refused: --application-logs-checked goes with --forget-data-key",
              file=sys.stderr)
        return 2
    from app.core.config import get_settings
    from app.services.workspace import default_workspace_context

    name = gb.gateway_name()
    if not target_allowed(name):
        print(f"refused: {name!r} is not a platform gateway", file=sys.stderr)
        return 2
    function_arn = args.function_arn or str(
        (get_settings().resources or {}).get("policy_interceptor_function_arn") or "")
    if not _FUNCTION.match(function_arn):
        print(f"refused: {function_arn!r} is not a launchpad-policy-interceptor function "
              "(run the policy-interceptor bootstrap stage or pass --function-arn)",
              file=sys.stderr)
        return 2
    control = control_client(default_workspace_context())
    gateway_id = _gateway_id(control, name)
    if args.verify:
        if args.apply or args.detach:
            print("refused: --verify reads only; give it alone", file=sys.stderr)
            return 2
        return _verify(gateway_id, args.coa_runtime_arn or "",
                       expected_data_key=args.coa_user_token_key,
                       require_data_key=args.require_data_key)
    if args.forget_data_key:
        return _forget_data_key(gateway_id, apply=args.apply,
                                logs_checked=args.application_logs_checked)
    if not args.detach:
        return _attach(gateway_id, function_arn, apply=args.apply,
                       data_key=(args.coa_user_token_key or "").strip() or None)
    try:
        report = gb.set_interceptor(control, gateway_id, function_arn, attach=False,
                                    apply=args.apply,
                                    record=_recorder(gateway_id, function_arn))
    except RuntimeError as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, default=str))
    return 0


def _forget_data_key(gateway_id: str, *, apply: bool, logs_checked: bool = False) -> int:
    """Clear the data service's key recorded for the gateway
    (``coa_gateway_identity.forget_data_key``)."""
    from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
    from app.core.errors import AppError
    from app.services import coa_gateway_identity

    with SessionLocal() as db:
        try:
            report = coa_gateway_identity.forget_data_key(
                db, DEFAULT_WORKSPACE_ID, gateway_id, apply=apply,
                operator="attach_policy_interceptor", logs_checked=logs_checked,
                log=lambda line: print(line, file=sys.stderr))
        except AppError as exc:
            print(f"FAILED: {exc.code}: {exc.message}", file=sys.stderr)
            return 1
    print(json.dumps(report, indent=2, default=str))
    return 0


def _verify(gateway_id: str, runtime_arn: str, *, require_data_key: bool = False,
            expected_data_key: str | None = None) -> int:
    """Print what ``coa_gateway_identity.verify`` found; 1 when the sealed path is not whole."""
    from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
    from app.core.errors import AppError
    from app.services import coa_gateway_identity

    with SessionLocal() as db:
        try:
            report = coa_gateway_identity.verify(db, DEFAULT_WORKSPACE_ID, gateway_id,
                                                 runtime_arn=runtime_arn,
                                                 require_data_key=require_data_key,
                                                 expected_data_key=expected_data_key)
        except AppError as exc:
            print(f"FAILED: {exc.code}: {exc.message}", file=sys.stderr)
            return 1
    print(json.dumps(report, indent=2, default=str))
    for problem in report["problems"]:
        print(f"NOT WHOLE: {problem}", file=sys.stderr)
    for line in report["unconfirmed"]:
        print(f"NOT CONFIRMED: {line}", file=sys.stderr)
    for line in report["unsealed"]:
        print(f"NOT SEALED FOR THE DATA SERVICE: {line}", file=sys.stderr)
    return 0 if report["ok"] else 1


def _attach(gateway_id: str, function_arn: str, *, apply: bool,
            data_key: str | None = None) -> int:
    """Seal key, engine key, grant, bundle, ``UpdateGateway``, ledger — in that order."""
    from app.core.config import get_settings
    from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
    from app.core.errors import AppError
    from app.services import coa_gateway_identity

    recorded = str((get_settings().resources or {}).get("policy_interceptor_function_arn") or "")
    if function_arn != recorded:
        print("refused: attach uses the function of the policy-interceptor stage "
              f"({recorded or 'none recorded'}) — the bundle and the grant are written for "
              "it; --function-arn is for --detach", file=sys.stderr)
        return 2
    with SessionLocal() as db:
        try:
            report = coa_gateway_identity.attach(
                db, DEFAULT_WORKSPACE_ID, gateway_id, apply=apply,
                operator="attach_policy_interceptor", data_key=data_key,
                log=lambda line: print(line, file=sys.stderr))
        except AppError as exc:
            print(f"FAILED: {exc.code}: {exc.message}", file=sys.stderr)
            return 1
        except RuntimeError as exc:
            print(f"FAILED: {exc}", file=sys.stderr)
            return 1
    print(json.dumps(report, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
