#!/usr/bin/env python
"""What the Gateway interceptor's own code adds to one tool call — measured on this machine,
repeatably, without AWS (contract amendment 18).

    cd backend && LAUNCHPAD_ENV_NAME=t1 uv run python scripts/measure_interceptor_latency.py
    cd backend && LAUNCHPAD_ENV_NAME=t1 uv run python scripts/measure_interceptor_latency.py \\
        --calls 5000 --groups 20 --json

It runs the Lambda's handler in-process over a bundle built by the hub's own writer for a
gateway WITHOUT a policy engine (`attachment: null` — what a gateway attached only for the
COA target has), with a throwaway signing key and a throwaway seal key, and times the
REQUEST pass of:

* a call of the COA target that carries a person's sealed token (verify the principal
  token, open the sealed token, write the two keys);
* a call of another target (verify nothing more than the bundle asks, strip the two keys);
* the first call of a fresh container (the same, plus reading and parsing the bundle and
  the seal key — the S3 round trips are NOT in it: the objects are served from memory).

What this does NOT measure, and only a real gateway can: the Lambda invocation itself (warm
and cold start), the S3 reads inside the VPC, the network between the Gateway and the
function, and the response pass through the Gateway. Those are checked on a deployed
environment. Nothing here is a secret: every key is
made for the run and dropped with it.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import secrets
import statistics
import sys
import time
from types import SimpleNamespace
from typing import Any

GATEWAY = "gw-measure"
BUCKET = "measure-bucket"
TARGET = "coa"


def _sample_token(groups: int) -> str:
    """Shaped like the provider's access token (RS256-2048: a 342-character signature) for a
    person in ``groups`` groups. The interceptor never reads it; only its length matters."""
    part = lambda value: base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()  # noqa: E731
    header = part({"alg": "RS256", "typ": "JWT", "kid": secrets.token_urlsafe(32)})
    claims = part({
        "exp": 1900000900, "iat": 1900000000, "jti": secrets.token_hex(16),
        "iss": "https://idp.example.test/realms/example", "aud": "coa-mcp",
        "sub": "f:" + secrets.token_hex(16), "typ": "Bearer", "azp": "launchpad-web",
        "sid": secrets.token_hex(16), "scope": "openid email profile",
        "email": "person@example.test", "preferred_username": "person",
        "groups": [f"/data-domain-{index:02d}/analysts-{secrets.token_hex(8)}"
                   for index in range(groups)],
    })
    signature = base64.urlsafe_b64encode(secrets.token_bytes(256)).rstrip(b"=").decode()
    return f"{header}.{claims}.{signature}"


class _World:
    """One gateway: a bundle, a seal key, a signer, an agent role."""

    def __init__(self, groups: int) -> None:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import Prehashed

        from app.core.naming import current_env_name
        from app.policy.contracts import codec
        from app.policy.interceptor import bundle as bundle_mod
        from app.services import coa_seal, policy_bundle, principal_token

        key = ec.generate_private_key(ec.SECP256R1())
        self.kid = "kid-measure-0001"
        self._sign = lambda digest: key.sign(digest, ec.ECDSA(Prehashed(hashes.SHA256())))
        self.agent_id, self.role = "ag_measure01", "launchpad-agent-measure-0001"
        self.arn = f"arn:aws-cn:iam::111122223333:role/{self.role}"
        self.seal_kid, self.seal_key = coa_seal.new_kid(), secrets.token_bytes(32)
        raw = policy_bundle.build_gateway_bundle(
            gateway_id=GATEWAY,
            gateway_arn=f"arn:aws-cn:bedrock-agentcore:cn-northwest-1:111122223333:gateway/{GATEWAY}",
            version=1, env=current_env_name(), hub_role="launchpad-cn-ops-measure",
            pubkeys={self.kid: codec.public_key_spki_b64(key.public_key())},
            role_map={self.role: {"agent_id": self.agent_id, "ws": "default",
                                  "method": "zip_runtime", "system": False, "byoc": False,
                                  "exempt": False}},
            attachment=None, endpoints=["10.0.0.1:7443"], shards=1, seal_keys=[self.seal_kid])
        self.gateway_arn = raw["gateway_arn"]
        self.objects = {
            bundle_mod.bundle_key(GATEWAY, 1): json.dumps(raw).encode(),
            bundle_mod.pointer_key(GATEWAY):
                json.dumps(bundle_mod.pointer(GATEWAY, 1, "t")).encode(),
            raw["engine"]["key_s3_key"]: bytes(32),
            bundle_mod.seal_key_key(GATEWAY, self.seal_kid): self.seal_key,
        }
        self.person_token = _sample_token(groups)
        self._codec, self._coa_seal, self._principal_token = codec, coa_seal, principal_token
        self._bundle_mod = bundle_mod

    def deps(self) -> Any:
        from app.policy.interceptor import core

        source = self._bundle_mod.BundleSource(
            bucket=BUCKET, gateway_id=GATEWAY, fetch=lambda _bucket, key: self.objects[key])
        return core.Deps(source=source, engine=lambda *_a, **_k: None, audit=lambda _line: None)

    def token(self) -> str:
        """A principal token of a person with their COA token sealed in — a new one per call,
        as every turn has its own."""
        claims = self._principal_token.build_claims(
            workspace_id="default", agent_id=self.agent_id, session_id=secrets.token_hex(20),
            tsv=0, channel="chat", method="zip_runtime",
            principal=self._principal_token.TokenPrincipal.user("person", role="member"))
        coa = self._coa_seal.sealed_claim(
            claims, token=self.person_token, sub="f:measure-subject",
            ref={"sessionId": claims["sid"], "turn": "t-1", "entry": "console"},
            key=(self.seal_kid, self.seal_key))
        return self._codec.encode_token(self._principal_token.with_coa(claims, coa),
                                        kid=self.kid, signer=self._sign)

    def event(self, tool: str, token: str) -> dict[str, Any]:
        return {"mcp": {"gatewayRequest": {
            "context": {"identity": {"awsPrincipalArn": self.arn}},
            "body": {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                     "params": {"name": tool, "arguments": {"query": "revenue by region"},
                                "_meta": {"launchpad/principal": token}}}}}}

    def context(self) -> Any:
        return SimpleNamespace(aws_request_id="measure", client_context=SimpleNamespace(
            custom={"GATEWAY_ARN": self.gateway_arn, "REQUEST_ID": "measure"}))


def _summary(samples_ms: list[float]) -> dict[str, float]:
    ordered = sorted(samples_ms)
    pick = lambda q: ordered[min(len(ordered) - 1, int(q * len(ordered)))]  # noqa: E731
    return {"n": len(ordered), "p50_ms": round(pick(0.50), 3), "p95_ms": round(pick(0.95), 3),
            "p99_ms": round(pick(0.99), 3), "mean_ms": round(statistics.fmean(ordered), 3),
            "max_ms": round(ordered[-1], 3)}


def measure(calls: int, groups: int, cold: int) -> dict[str, Any]:
    from app.policy.interceptor import core, handler

    os.environ[core.COA_TARGET_ENV] = TARGET
    world = _World(groups)
    context = world.context()

    def timed(deps: Any, tool: str, token: str, *, forwarded_with_token: bool) -> float:
        event = world.event(tool, token)
        started = time.perf_counter()
        out = handler.handle(event, context, deps)["mcp"]
        elapsed = (time.perf_counter() - started) * 1000
        sent = (out.get("transformedGatewayRequest") or {}).get("body", {}).get("params", {})
        meta = sent.get("_meta") or {}
        if "transformedGatewayRequest" not in out:
            raise SystemExit(f"the call of {tool} was not forwarded: {json.dumps(out)[:300]}")
        if forwarded_with_token != (meta.get("coa/user-token") == world.person_token):
            raise SystemExit(f"the call of {tool} did not come out as expected")
        return elapsed

    warm = world.deps()
    timed(warm, f"{TARGET}___query", world.token(), forwarded_with_token=True)  # load the bundle
    tokens = [world.token() for _ in range(calls)]
    coa = [timed(warm, f"{TARGET}___query", token, forwarded_with_token=True) for token in tokens]
    other = [timed(warm, "other-target___lookup", token, forwarded_with_token=False)
             for token in tokens]
    first = [timed(world.deps(), f"{TARGET}___query", world.token(), forwarded_with_token=True)
             for _ in range(cold)]
    return {
        "principal_token_chars": len(tokens[0]), "person_token_chars": len(world.person_token),
        "groups": groups,
        "coa_call_warm": _summary(coa), "other_call_warm": _summary(other),
        "coa_call_first_in_container": _summary(first),
        "not_measured": ["Lambda invocation (warm and cold start)", "S3 reads inside the VPC",
                         "Gateway to function network", "the response pass through the Gateway"],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--calls", type=int, default=2000, help="warm calls per kind (default 2000)")
    ap.add_argument("--groups", type=int, default=10,
                    help="groups in the person's token — its length (default 10)")
    ap.add_argument("--cold", type=int, default=50, help="fresh-container first calls (default 50)")
    ap.add_argument("--json", action="store_true", help="print the result as JSON only")
    args = ap.parse_args(argv)
    if args.calls < 1 or args.cold < 1 or not 0 <= args.groups <= 60:
        ap.error("--calls and --cold are at least 1; --groups is 0 to 60")
    result = measure(args.calls, args.groups, args.cold)
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    print(f"principal token {result['principal_token_chars']} characters "
          f"(the person's token {result['person_token_chars']}, {args.groups} groups)")
    for name, label in (("coa_call_warm", "COA call, warm"),
                        ("other_call_warm", "another target's call, warm"),
                        ("coa_call_first_in_container", "COA call, first in a container")):
        row = result[name]
        print(f"{label:34s} n={row['n']:5d}  p50 {row['p50_ms']:.3f} ms  p95 {row['p95_ms']:.3f} ms"
              f"  p99 {row['p99_ms']:.3f} ms  max {row['max_ms']:.3f} ms")
    print("not measured here: " + "; ".join(result["not_measured"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
