#!/usr/bin/env python3
"""Runs tokens through the product's own verifier (coa_common.auth), built the way the
API authorizer builds it (packages/control-plane/.../authorization/handler.py).

Run inside the repository's Python environment (`uv run python e2e-cn/tools/verifier_check.py`).
Tokens come from environment variables named E2E_TOKEN_<LABEL>; nothing is written but one
JSON document on stdout that contains no token. Read-only use of the product code.
"""

from __future__ import annotations

import json
import os
import sys

from coa_common.auth import build_token_authorizer, resolve_oidc_ca_bundle


def main() -> int:
    authorizer = build_token_authorizer(
        issuer=os.environ["JWKS_ISSUER"],
        client_id=os.environ.get("CLIENT_ID"),
        jwks_uri=os.environ.get("JWKS_URI") or None,
        group_claim_name=os.environ.get("GROUP_CLAIM_NAME", "groups"),
        ca_bundle=resolve_oidc_ca_bundle(),
    )
    out = {"authorizer": type(authorizer).__name__, "tokens": {}}
    for name, token in sorted(os.environ.items()):
        if not name.startswith("E2E_TOKEN_"):
            continue
        label = name[len("E2E_TOKEN_") :].lower()
        try:
            r = authorizer.validate(f"Bearer {token}")
            out["tokens"][label] = {
                "verdict": "accepted",
                "groups": r.groups,
                "groups_claim_in_token": "groups" in r.claims,
                "token_type": str(r.token_type),
                "has_email": bool(r.email),
            }
        except Exception as e:  # the authorizer raises ValueError for a refused token
            out["tokens"][label] = {
                "verdict": "rejected",
                "error": f"{type(e).__name__}: {e}".replace(token, "<TOKEN>"),
            }
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
