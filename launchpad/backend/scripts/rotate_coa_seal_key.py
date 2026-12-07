#!/usr/bin/env python
"""Rotate the seal key of this environment's gateway (contract amendment 18).

    cd backend && uv run python scripts/rotate_coa_seal_key.py            # dry run
    cd backend && uv run python scripts/rotate_coa_seal_key.py --apply

The hub seals a person's COA token into the principal token with the gateway's seal key;
the interceptor opens it. A key is an S3 object under the gateway's bundle prefix that only
the hub's role and the interceptor's role may read. Keys rotate on their own every seven
days where the gateway bundle is written; this command is an operator's rotation NOW — a
key that may have been read by somebody else, or a rehearsal.

What ``--apply`` does, in order:

1. creates a new key object (never rewrites one);
2. writes the gateway bundle that names it, so every interceptor container holds it within
   the bundle's 30 seconds — the hub seals with the new key only once it is 180 seconds old;
3. nothing else: the key before it is deleted by the bundle writer 1200 seconds after the
   new one came into use (a token sealed under it lives 15 minutes at most).

If the bundle cannot be written the new key is deleted again and the command fails: the hub
must never seal with a key the interceptor was not told of.

Prints key ids and ages only — never key material. Target: this host's own gateway.
"""

import argparse
import json
import sys
import time


def _keys(ctx, bucket: str, gateway_id: str, now: float) -> list[dict]:
    from app.services import coa_seal

    keys = coa_seal.list_keys(ctx, bucket, gateway_id, fresh=True)
    sealing = coa_seal.sealing_key(keys, now)
    return [{"kid": key.kid, "age_s": int(now - key.created),
             "seals_now": sealing is not None and key.kid == sealing.kid} for key in keys]


def main(argv: list[str] | None = None, *, now: float | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--apply", action="store_true", help="rotate (default: dry run)")
    args = ap.parse_args(argv)
    from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
    from app.services import coa_seal, policy_gateway_publish
    from app.services.workspace import context_for_workspace

    wall = time.time() if now is None else now
    ctx = context_for_workspace(DEFAULT_WORKSPACE_ID)
    resources = ctx.resources or {}
    gateway_id = str(resources.get("gateway_id") or "")
    bucket = str(resources.get("artifacts_bucket") or "")
    if not gateway_id or not bucket:
        print("refused: this environment has no gateway / artifacts bucket in its resource "
              "map", file=sys.stderr)
        return 2
    before = _keys(ctx, bucket, gateway_id, wall)
    report: dict = {"gateway_id": gateway_id, "apply": args.apply, "keys": before}
    if not before:
        print("refused: the gateway has no seal key — the attach step makes the first one "
              "(scripts/attach_policy_interceptor.py --apply)", file=sys.stderr)
        return 2
    if min(key["age_s"] for key in before) < coa_seal.ACTIVATE_AFTER_S:
        print("refused: a key younger than "
              f"{coa_seal.ACTIVATE_AFTER_S} s is not in use yet — a rotation is under way",
              file=sys.stderr)
        return 2
    if not policy_gateway_publish.configured():
        print("refused: the gateway bundle cannot be written (policy_engine_endpoints / "
              "policy_hub_role_arn are not set), so the interceptor could not be told of a "
              "new key", file=sys.stderr)
        return 2
    if not args.apply:
        print(json.dumps(report | {"would": "create a key, write the gateway bundle"},
                         indent=2))
        return 0
    new = coa_seal.rotate(ctx, bucket, gateway_id, now=wall)
    with SessionLocal() as db:
        written = policy_gateway_publish.publish_gateway(
            db, gateway_id, trigger="coa.seal_rotate", operator="rotate_coa_seal_key",
            workspace_id=DEFAULT_WORKSPACE_ID)
    if written is None:
        coa_seal.discard(ctx, bucket, gateway_id, new)
        print(f"FAILED: the gateway bundle was not written — the new key {new.kid} was "
              "deleted again and nothing changed; see the journal (gateway.bundle)",
              file=sys.stderr)
        return 1
    print(json.dumps(report | {
        "created": new.kid, "bundle_version": written["version"],
        "seals_after_s": coa_seal.ACTIVATE_AFTER_S,
        "earlier_keys_deleted_after_s": coa_seal.ACTIVATE_AFTER_S + coa_seal.RETIRE_AFTER_S,
        "keys": _keys(ctx, bucket, gateway_id, wall)}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
