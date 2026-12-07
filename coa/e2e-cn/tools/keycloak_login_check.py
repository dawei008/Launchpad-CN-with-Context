#!/usr/bin/env python3
"""Exercises the Keycloak-specific code of this package against a running realm:
certificate handling with a CA file, the sign-in form, the forced password change of a
user created with a temporary password, and the PKCE flow of the external MCP client.
Called by tools/keycloak_local.sh; writes evidence/<run-id>/keycloak-local/result.json.

It changes a user's password in the realm it is pointed at, so it runs against a realm on
this host only: an E2E_BASE_URL that is not a loopback address is refused.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib import cmd, config, oidc, tls
from lib.browser import open_browser
from lib.evidence import Item, Masker


def main() -> int:
    cfg = config.load()
    reason = cmd.not_local(cfg.base_url)
    if reason:
        cmd.refuse("keycloak_login_check", reason)
    # The one client of the realm a person signs in at without the console: the external MCP
    # client's. Its name is the initializer's (tools/keycloak_local.sh hands it over).
    client = cfg.mcp_client_id
    if not client:
        cmd.refuse("keycloak_login_check", "E2E_MCP_CLIENT_ID is not set: the client the realm was initialized with")
    masker = Masker(cfg.secrets)
    issuer = cfg.idp_realm_url
    it = Item(cfg, 2, "Keycloak sign-in code paths against a local realm (not the deployment)", masker,
              "local Keycloak image behind a TLS proxy on 127.0.0.1", subdir="keycloak-local")  # fmt: skip
    with it, open_browser(cfg) as (_b, new_context, facts):
        it.observe("certificate verified against the CA file", facts)
        it.check(
            "server certificate verifies against the CA file, IP address in SAN",
            facts.get("verified_against_ca") is True,
            facts.get("san"),
        )
        conf = oidc.discover(cfg, issuer)
        it.check("discovery document read with the CA file, issuer matches", conf["issuer"] == issuer, conf["issuer"])

        t = oidc.pkce_login(new_context, cfg, issuer, client, cfg.admin_user, cfg.admin_password)
        for v in t.values():
            if isinstance(v, str) and len(v) > 40:
                masker.add(v)
        c = oidc.safe_claims(t["id_token"])
        it.observe("administrator ID token claims", c)
        it.check(
            "administrator signs in through the form (authorization code + PKCE)",
            c.get("iss") == issuer and c.get("aud") == client,
            c,
        )
        it.check("administrator token carries the Admin group", c.get("groups") == ["Admin"], c.get("groups"))

        try:
            oidc.pkce_login(new_context, cfg, issuer, client, cfg.admin_user, "wrong-" + cfg.admin_password)
            it.check("a wrong password does not sign in", False)
        except Exception as e:
            it.check("a wrong password does not sign in", True, type(e).__name__)

        t2 = oidc.pkce_login(
            new_context, cfg, issuer, client, cfg.viewer_user, cfg.viewer_password, cfg.viewer_new_password
        )
        for v in t2.values():
            if isinstance(v, str) and len(v) > 40:
                masker.add(v)
        c2 = oidc.safe_claims(t2["id_token"])
        it.check(
            "non-admin with a temporary password is taken through the password-change form", c2.get("iss") == issuer, c2
        )
        it.check("non-admin token names no group", not c2.get("groups"), c2.get("groups"))
        it.observe("non-admin token: groups claim present", "groups" in c2)
        t3 = oidc.pkce_login(new_context, cfg, issuer, client, cfg.viewer_user, cfg.viewer_new_password)
        it.check("non-admin signs in again with the new password, no change form", bool(t3.get("id_token")))

        repo = os.environ.get("E2E_VERIFIER_REPO")
        if repo:
            # The product's verifier, configured as the API authorizer is, on the real tokens.
            env = {
                **os.environ,
                "JWKS_ISSUER": issuer,
                "CLIENT_ID": client,
                "GROUP_CLAIM_NAME": "groups",
                "COA_OIDC_CA_BUNDLE_FILE": cfg.ca_file,
                "E2E_TOKEN_ADMIN_ID": t["id_token"],
                "E2E_TOKEN_ADMIN_ACCESS": t["access_token"],
                "E2E_TOKEN_NOGROUP_ID": t3["id_token"],
                "E2E_TOKEN_NOGROUP_ACCESS": t3["access_token"],
            }
            for v in t3.values():
                if isinstance(v, str) and len(v) > 40:
                    masker.add(v)
            r = subprocess.run(
                ["uv", "run", "--quiet", "python", str(Path(__file__).with_name("verifier_check.py"))],
                cwd=repo,
                env=env,
                capture_output=True,
                text=True,
                timeout=300,
            )
            it.save_text("verifier-check.json", r.stdout or r.stderr)
            res = json.loads(r.stdout)["tokens"] if r.returncode == 0 and r.stdout.strip().startswith("{") else {}
            it.observe(
                "product verifier (coa_common.auth, API-authorizer settings) on the real tokens", res or r.stderr[-400:]
            )
            ng = res.get("nogroup_id", {})
            it.check(
                "product verifier accepts the ID token of a user in no group, with groups = []",
                ng.get("verdict") == "accepted" and ng.get("groups") == [],
                ng,
            )

        with httpx.Client(verify=tls.httpx_verify(cfg), timeout=20) as h:
            codes = {
                p: h.get(cfg.base_url + p).status_code
                for p in ("/idp/admin/", "/idp/realms/master/", "/idp/health/ready")
            }
        it.check(
            "admin, master-realm and health paths answer 404 through the proxy", set(codes.values()) == {404}, codes
        )
    return 0 if it.status == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
