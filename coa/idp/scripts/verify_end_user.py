#!/usr/bin/env python3
# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The end user of a call on a service MCP runtime, with tokens the real identity provider issued.

Contract: ``docs/cn/interfaces/mcp-service-identity.md`` section 3a. Run against the local gate
left running by ``idp/scripts/run_local.sh --keep``, with the gate's environment (the
variables ``run_local.sh`` exports; see ``docs/cn/interfaces/mcp-service-identity.md`` section 3a).

What is real: Keycloak (the image of ``idp/keycloak``), the Launchpad login client as the
initializer creates it, users signed in with code + PKCE + secret and their access tokens
obtained with the refresh token (what the console's back end does every turn), a service
identity's client and its client-credentials token, the entry stand-in's TLS, the key-only
listener; the service runtime's code (``coa_mcp``: FastMCP over its HTTP transport, the six
service tools, the verifier, the stock tools, the grant resolver with the seed policies) and
serve's own verification of the token it is handed (``coa_serve.auth``).

What is a stand-in: the grants table (a dictionary), serve's query engine (it answers with who
it verified the caller to be), the DynamoDB gate, Secrets Manager and SSM (they return the
gate's values). No AWS access.

Exit status 0 when every check passed.
"""

from __future__ import annotations

import base64
import dataclasses
import json
import logging
import os
import secrets
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "init"))

import idp_init  # noqa: E402
import requests  # noqa: E402
import structlog  # noqa: E402
import verify_oidc as gate  # noqa: E402

# The gate module silences the library's log lines; here they are what is checked.
structlog.reset_defaults()
for noisy in ("mcp", "httpx"):
    logging.getLogger(noisy).setLevel(logging.WARNING)

GATE_JWKS = f"{gate.ENV['IDP_GATE_JWKS_ORIGIN']}{gate.REALM_PATH}/protocol/openid-connect/certs"
NS = "1111aaaa-2222-4333-8444-555555555555"
OTHER_NS = "99999999-2222-4333-8444-555555555555"
RESULTS: list[dict[str, str]] = []


def check(what: str, condition: bool, detail: str = "") -> bool:
    RESULTS.append({"status": "PASS" if condition else "FAIL", "what": what, "detail": detail})
    print(f"{'PASS' if condition else 'FAIL'} user  {what}" + (f" -- {detail}" if detail else ""), flush=True)
    return condition


def info(what: str, detail: str = "") -> None:
    RESULTS.append({"status": "INFO", "what": what, "detail": detail})
    print(f"INFO user  {what}" + (f" -- {detail}" if detail else ""), flush=True)


# The runtimes' settings, before their modules are imported (they read some at import).
os.environ.update(
    {
        "AWS_REGION": "cn-northwest-1",
        "AWS_DEFAULT_REGION": "cn-northwest-1",
        "ROLES_TABLE_NAME": "roles-table",
        "SCL_MCP_MODE": "true",
        # serve behind a service runtime: IAM inbound, its own verification of the forwarded token.
        "AGENTCORE_INBOUND_AUTH": "iam",
        "JWT_ISSUER_URL": gate.ISSUER,
        "JWT_CLIENT_ID": f"{gate.CLIENT_ID},{idp_init.SERVICE_AUDIENCE},{idp_init.DELEGATED_AUDIENCE}",
        "JWT_JWKS_URI": GATE_JWKS,
        "COA_DELEGATED_AUDIENCE": idp_init.DELEGATED_AUDIENCE,
    }
)
for name in ("COA_OIDC_CA_BUNDLE_PEM", "COA_OIDC_CA_BUNDLE_FILE", "MCP_SERVICE_PRINCIPAL"):
    os.environ.pop(name, None)

# The runtimes' own packages: installed by `uv sync --all-packages`, untyped for mypy
# (pyproject.toml names them in a [[tool.mypy.overrides]] entry).
import coa_authorization  # noqa: E402
from coa_common.agentcore_inbound import FORWARDED_TOKEN_HEADER  # noqa: E402
from coa_mcp import server  # noqa: E402
from coa_mcp.auth import grant_resolver  # noqa: E402
from coa_mcp.end_user import (  # noqa: E402
    ACTIVE_CACHE_S,
    CALLER_REF_META_KEY,
    USER_TOKEN_META_KEY,
    EndUserVerifier,
)
from coa_mcp.service_mode import ServiceConfig, ServiceControl  # noqa: E402
from coa_mcp.service_tools import TOOL_NAMES, ServiceFastMCP, register_service_tools  # noqa: E402
from coa_serve import auth as serve_auth  # noqa: E402
from coa_serve.role_resolver import ResolvedProfile as ServeProfile  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

SEED = Path(coa_authorization.__file__).parent / "seed"
POLICIES = "\n".join(path.read_text() for path in sorted(SEED.glob("*.cedar")))
CA_PEM = Path(gate.CA_FILE).read_text()


class _Ssm:
    def get_parameter(self, Name: str) -> dict[str, Any]:  # noqa: N803
        return {"Parameter": {"Value": CA_PEM}}


class _Clock:
    """Wall-clock time, movable forward: so "a minute later" does not take a minute."""

    def __init__(self) -> None:
        self.ahead = 0.0

    def __call__(self) -> float:
        return time.time() + self.ahead


class _Serve:
    """Serve's inbound side as deployed, in front of a query engine that says who is asking."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def invoke(self, payload: dict, token: str, *, runtime_session_id: str | None = None) -> dict:
        context = SimpleNamespace(request_headers={FORWARDED_TOKEN_HEADER.lower(): token})
        try:
            claims = serve_auth.TokenClaims._from_forwarded_token(context)
        except serve_auth.InboundIdentityError as exc:
            self.calls.append({"refused": str(exc)})
            return {"error": "Unauthorized", "message": str(exc), "requestId": "r", "statusCode": 401}
        seen = {
            "subject": claims.user_id,
            "email": claims.email,
            "groups": claims.groups,
            "delegated": claims.delegated,
            "callerRef": payload.get("callerRef"),
            "profile": payload["profile"],
            "runtime_session_id": runtime_session_id,
        }
        self.calls.append(seen)
        return {"result": {"askedBy": claims.email or claims.user_id}, "requestId": f"req-{len(self.calls)}"}


class Runtime:
    """A service runtime of the MCP endpoint, as its container assembles it, called over HTTP."""

    def __init__(self, principal: str) -> None:
        self.config = ServiceConfig(
            principal=principal,
            table_name="local-gate-calls",
            runtime_arn_parameter="/local/gate/runtime-arn",
            runtime_name="local_gate_mcp_svc",
            ca_parameter="/local/gate/entry/ca-certificate",
            user_issuer=gate.ISSUER,
            user_userinfo_url=f"{gate.ISSUER}/protocol/openid-connect/userinfo",
            user_audience=idp_init.DELEGATED_AUDIENCE,
            user_authorized_parties=(idp_init.LAUNCHPAD_CLIENT_ID,),
            user_jwks_uri=GATE_JWKS,
        )
        self.grants: dict[str, dict[str, Any]] = {}
        self.serve = _Serve()
        self.clock = _Clock()
        self.gate_calls = 0
        runtime = self

        def resolve_profile(user_id: str, groups: list[str], namespace: str = "", email: str = "") -> ServeProfile:
            keys = [f"sub:{user_id}", *([f"email:{email}"] if email else []), *(f"group:{g}" for g in groups)]
            found = [runtime.grants[key] for key in keys if key in runtime.grants]
            return ServeProfile(
                user_id=user_id,
                groups=groups,
                email=email,
                global_roles=[role for grant in found for role in grant.get("global_roles", [])],
                resource_roles=[role for grant in found for role in grant.get("resource_roles", [])],
            )

        class _Gate:
            """The call gate's two steps. The namespace the service opens is in the
            identity's control item, read at the start of every call — not in the configuration."""

            def control(self) -> ServiceControl:
                return ServiceControl(namespaces=(NS,), calls_per_minute=600, calls_per_day=100000)

            def admit(self, control: ServiceControl, now: float | None = None) -> None:
                runtime.gate_calls += 1

        import coa_serve.role_resolver as role_resolver

        role_resolver.resolve_profile = resolve_profile  # type: ignore[assignment]
        grant_resolver._load_policies = lambda *_: (POLICIES, {"default"})  # type: ignore[assignment]
        grant_resolver._ROLES_TABLE = "roles-table"
        server.service_config = self.config
        server._get_cm_client = lambda: self.serve  # type: ignore[assignment]
        self.mcp = ServiceFastMCP(self.config, name="coa", stateless_http=True)
        for name in TOOL_NAMES:
            self.mcp.add_tool(getattr(server, name), name=name)
        self.verifier = EndUserVerifier(self.config, ssm_client=_Ssm(), clock=self.clock)
        register_service_tools(
            self.mcp,
            self.config,
            stock={name: getattr(server, name) for name in TOOL_NAMES},
            gate=_Gate(),  # type: ignore[arg-type]
            verifier=self.verifier,
        )
        self._client = TestClient(self.mcp.streamable_http_app(), base_url="http://127.0.0.1:8000")
        self._client.__enter__()
        self._id = 0
        self.logs: list[Any] = []

    def close(self) -> None:
        self._client.__exit__(None, None, None)

    def call(self, meta: dict[str, Any] | None, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """One ``tools/call`` of ``query``; returns what the caller sees and the audit line."""
        self._id += 1
        params: dict[str, Any] = {"name": "query", "arguments": arguments or {"query": "revenue by region"}}
        if meta is not None:
            params["_meta"] = meta
        with structlog.testing.capture_logs() as logs:
            response = self._client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": self._id, "method": "tools/call", "params": params},
                headers={"Accept": "application/json, text/event-stream"},
            )
        self.logs.extend(logs)
        data = next(line for line in response.text.splitlines() if line.startswith("data: "))
        result = json.loads(data.removeprefix("data: "))["result"]
        audit = [entry for entry in logs if entry["event"] == "mcp_service_call"]
        return {
            "error": bool(result.get("isError")),
            "text": result["content"][0]["text"],
            "audit": audit[-1] if audit else {},
        }


def meta_for(token: Any, subject: str | None, **ref: Any) -> dict[str, Any]:
    caller_ref: dict[str, Any] = {"agentId": "hub", "sessionId": "ses_e2e", "turn": "t-1", **ref}
    if subject is not None:
        caller_ref["userSub"] = subject
    return {USER_TOKEN_META_KEY: token, CALLER_REF_META_KEY: caller_ref}


def refused(outcome: dict[str, Any], code: str, reason: str) -> bool:
    return (
        outcome["error"]
        and f"coa.identity.{code}: " in outcome["text"]
        and (outcome["audit"].get("outcome"), outcome["audit"].get("reason")) == ("refused", reason)
    )


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def main() -> int:
    discovery = requests.get(f"{gate.ISSUER}/.well-known/openid-configuration", verify=gate.CA_FILE, timeout=10).json()
    console = gate.ENV.get("IDP_GATE_LAUNCHPAD_ORIGIN", "https://127.0.0.1:28444")
    spec = idp_init.launchpad_login_client(console)
    config = dataclasses.replace(gate.CONFIG, login_clients=(spec,))
    admin = idp_init.KeycloakAdmin(config)
    gate.initialize_again(config, "unused-" + secrets.token_hex(4))
    client = idp_init.find_login_client(admin, config, spec.client_id) or {}
    secret = idp_init.read_login_client_secret(admin, config, str(client["id"]))
    callback = spec.redirect_uris[0]
    service_name = "e2e" + secrets.token_hex(3)
    other_spec: idp_init.LoginClient | None = None
    people: list[str] = []

    def person(label: str, groups: tuple[str, ...] = ("launchpad-users",)) -> dict[str, Any]:
        email = f"{label}-{secrets.token_hex(4)}@example.com"
        password = "E2e-" + secrets.token_hex(8)
        idp_init.ensure_user(admin, config, email=email, password=password, groups=groups, temporary=False)
        people.append(email)
        return {"email": email, "password": password}

    def sign_in(who: dict[str, Any], *, client_id: str = spec.client_id, client_secret: str = secret) -> dict[str, Any]:
        tokens, _session, _action = gate.login(
            discovery,
            email=who["email"],
            password=who["password"],
            redirect_uri=callback if client_id == spec.client_id else other_callback,
            client_id=client_id,
            client_secret=client_secret,
        )
        return tokens

    def refresh(tokens: dict[str, Any]) -> requests.Response:
        """What the console's back end does at the start of a turn."""
        return gate.token_request(
            discovery,
            {
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
                "client_id": spec.client_id,
                "client_secret": secret,
            },
        )

    runtime: Runtime | None = None
    other_callback = "https://127.0.0.1:28445/callback"
    try:
        # ── the service identity, as the initializer makes it ───────────────
        internal_id, _created = idp_init.ensure_service_client(admin, config, service_name)
        idp_init.set_service_client_enabled(admin, config, service_name, True)
        service_secret = idp_init.read_service_client_secret(admin, config, internal_id)
        principal = idp_init.service_account_subject(admin, config, internal_id)
        runtime = Runtime(principal)

        # ── a user with a grant ─────────────────────────────────────────────
        analyst = person("analyst")
        analyst_tokens = sign_in(analyst)
        refreshed = refresh(analyst_tokens)
        token = refreshed.json()["access_token"]
        _header, claims = gate.unverified(token)
        subject = claims["sub"]
        check(
            "the token the console's back end gets with the refresh token is what the contract describes",
            refreshed.status_code == 200
            and claims.get("aud") == idp_init.DELEGATED_AUDIENCE
            and claims.get("azp") == spec.client_id
            and claims["exp"] - claims["iat"] == 900
            and claims.get("email") == analyst["email"]
            and claims.get("groups") == ["launchpad-users"],
            json.dumps(
                {k: claims.get(k) for k in ("aud", "azp", "groups")} | {"lifetime_s": claims["exp"] - claims["iat"]}
            ),
        )
        runtime.grants = {
            f"email:{analyst['email']}": {"resource_roles": [{"role": "data-analyst", "resourceUID": NS}]}
        }

        outcome = runtime.call(meta_for(token, subject))
        seen = runtime.serve.calls[-1] if runtime.serve.calls else {}
        check(
            "a valid token: the call runs as that user, and serve verifies the same token and sees the same user",
            not outcome["error"]
            and seen.get("email") == analyst["email"]
            and seen.get("subject") == subject
            and seen.get("groups") == ["launchpad-users"]
            and seen.get("delegated") is True,
            json.dumps({k: seen.get(k) for k in ("delegated", "groups")} | {"error": outcome["error"]}),
        )
        check(
            "the audit line names the end user, the service identity and the caller's reference",
            (outcome["audit"].get("identity"), outcome["audit"].get("end_user"), outcome["audit"].get("end_user_email"))
            == ("user", subject, analyst["email"])
            and outcome["audit"].get("principal") == principal
            and (outcome["audit"].get("caller_agent_id"), outcome["audit"].get("caller_turn")) == ("hub", "t-1"),
            json.dumps(
                {
                    k: outcome["audit"].get(k)
                    for k in ("identity", "caller_agent_id", "caller_session_id", "caller_turn")
                }
            ),
        )
        check(
            "the caller's reference reaches serve for the trace record, without the stated subject",
            seen.get("callerRef") == {"agentId": "hub", "sessionId": "ses_e2e", "turn": "t-1"},
            json.dumps(seen.get("callerRef")),
        )
        check(
            "the answer carries serve's request id at the top level",
            json.loads(outcome["text"]).get("requestId", "").startswith("req-"),
            outcome["text"][:80].replace("\n", " "),
        )
        outcome = runtime.call(meta_for(token, subject), {"query": "x", "namespaceId": OTHER_NS})
        check(
            "the pin still comes first: another namespace is refused whoever the user is",
            outcome["error"] and outcome["audit"].get("reason") == "namespace_not_pinned",
            outcome["audit"].get("reason", ""),
        )

        # ── tokens that are not a user's delegation ─────────────────────────
        served = len(runtime.serve.calls)
        outcome = runtime.call(meta_for(analyst_tokens["id_token"], subject))
        check(
            "the console's ID token of the same user is refused (audience)",
            refused(outcome, "token_audience", "user_token_audience"),
            outcome["audit"].get("reason", ""),
        )
        web_tokens, _s, _a = gate.login(discovery, email=analyst["email"], password=analyst["password"])
        outcome = runtime.call(meta_for(web_tokens["id_token"], subject))
        check(
            "COA's own web ID token of the same user is refused (audience)",
            refused(outcome, "token_audience", "user_token_audience"),
            outcome["audit"].get("reason", ""),
        )
        outcome = runtime.call(meta_for(web_tokens["access_token"], subject))
        check(
            "COA's own web access token is refused",
            outcome["error"] and outcome["audit"].get("reason") in ("user_token_audience", "user_token_claims"),
            outcome["audit"].get("reason", ""),
        )
        # A token of the service client itself, by client credentials: no caller may pass it off as a user's.
        own = gate.token_request(
            discovery,
            {
                "grant_type": "client_credentials",
                "client_id": idp_init.service_client_id(service_name),
                "client_secret": service_secret,
            },
        ).json()["access_token"]
        outcome = runtime.call(meta_for(own, principal))
        check(
            "the service identity's own token, sent as a user token, is refused (audience)",
            refused(outcome, "token_audience", "user_token_audience"),
            outcome["audit"].get("reason", ""),
        )
        outcome = runtime.call(meta_for(analyst_tokens["refresh_token"], subject))
        check(
            "the refresh token is refused",
            refused(outcome, "token_invalid", "user_token_invalid"),
            outcome["audit"].get("reason", ""),
        )
        head, payload, signature = token.split(".")
        outcome = runtime.call(meta_for(f"{head}.{payload}.{signature[:-8]}AAAAAAAA", subject))
        check(
            "a wrong signature is refused",
            refused(outcome, "token_invalid", "user_token_invalid"),
            outcome["audit"].get("reason", ""),
        )
        admin_claims = _b64(json.dumps({**claims, "email": "admin@example.com", "groups": ["Admin"]}).encode())
        outcome = runtime.call(meta_for(f"{head}.{admin_claims}.{signature}", subject))
        check(
            "a payload changed to an administrator's under the real signature is refused",
            refused(outcome, "token_invalid", "user_token_invalid"),
            outcome["audit"].get("reason", ""),
        )
        kid = json.loads(base64.urlsafe_b64decode(head + "=" * (-len(head) % 4)))["kid"]
        unsigned = _b64(json.dumps({"alg": "none", "typ": "JWT", "kid": kid}).encode())
        outcome = runtime.call(meta_for(f"{unsigned}.{payload}.", subject))
        check(
            "the algorithm swapped to none is refused",
            refused(outcome, "token_invalid", "user_token_invalid"),
            outcome["audit"].get("reason", ""),
        )
        import hashlib
        import hmac

        from cryptography.hazmat.primitives import serialization
        from jwt.algorithms import RSAAlgorithm

        keys = requests.get(GATE_JWKS, timeout=10).json()["keys"]
        public = RSAAlgorithm.from_jwk(json.dumps(next(k for k in keys if k["kid"] == kid)))
        pem = public.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)  # type: ignore[union-attr]
        confused = _b64(json.dumps({"alg": "HS256", "typ": "JWT", "kid": kid}).encode())
        mac = hmac.new(pem, f"{confused}.{payload}".encode(), hashlib.sha256).digest()
        outcome = runtime.call(meta_for(f"{confused}.{payload}.{_b64(mac)}", subject))
        check(
            "the algorithm swapped to HS256 with the realm's public key as the secret is refused",
            refused(outcome, "token_invalid", "user_token_invalid"),
            outcome["audit"].get("reason", ""),
        )
        outcome = runtime.call(meta_for("", subject))
        check(
            "an empty token is not 'no token': refused",
            refused(outcome, "token_malformed", "user_token_malformed"),
            outcome["audit"].get("reason", ""),
        )
        check(
            "none of those calls reached serve",
            len(runtime.serve.calls) == served,
            str(len(runtime.serve.calls) - served),
        )

        # ── another application of the realm with the same audience ─────────
        other_spec = idp_init.LoginClient(
            client_id="e2e-console-" + secrets.token_hex(3),
            redirect_uris=(other_callback,),
            audience=idp_init.DELEGATED_AUDIENCE,
            groups=True,
        )
        other_internal, _c = idp_init.ensure_login_client(admin, config, other_spec)
        other_secret = idp_init.read_login_client_secret(admin, config, other_internal)
        other_tokens = sign_in(analyst, client_id=other_spec.client_id, client_secret=other_secret)
        _h, other_claims = gate.unverified(other_tokens["access_token"])
        outcome = runtime.call(meta_for(other_tokens["access_token"], subject))
        check(
            "a token for the same audience and the same user from another login client is refused (authorized party)",
            other_claims.get("aud") == idp_init.DELEGATED_AUDIENCE
            and other_claims.get("azp") == other_spec.client_id
            and refused(outcome, "token_audience", "user_token_audience"),
            json.dumps(
                {
                    "aud": other_claims.get("aud"),
                    "azp": "another login client",
                    "reason": outcome["audit"].get("reason"),
                }
            ),
        )

        # ── a user without a grant; the caller's reference ──────────────────
        outsider = person("outsider")
        outsider_token = refresh(sign_in(outsider)).json()["access_token"]
        outsider_subject = gate.unverified(outsider_token)[1]["sub"]
        runtime.grants[f"sub:{principal}"] = {"resource_roles": [{"role": "mcp-service-reader", "resourceUID": NS}]}
        outcome = runtime.call(meta_for(outsider_token, outsider_subject))
        check(
            "a user without a grant is refused, although the service identity holds one",
            outcome["error"]
            and "coa.identity.not_authorized: " in outcome["text"]
            and (outcome["audit"].get("reason"), outcome["audit"].get("identity")) == ("no_grant", "user"),
            json.dumps({k: outcome["audit"].get(k) for k in ("reason", "identity")}),
        )
        check(
            "what the caller reads names neither the user, the service identity nor the namespace; the audit line does",
            not [
                internal
                for internal in (outsider_subject, outsider["email"], principal, NS)
                if internal in outcome["text"]
            ]
            and (outcome["audit"].get("end_user"), outcome["audit"].get("principal"), outcome["audit"].get("namespace"))
            == (outsider_subject, principal, NS),
            outcome["text"][:120],
        )
        outcome = runtime.call(meta_for(token, outsider_subject))
        check(
            "a token of one user under the reference of another is refused",
            refused(outcome, "caller_ref_mismatch", "caller_ref_mismatch"),
            outcome["audit"].get("reason", ""),
        )
        outcome = runtime.call({USER_TOKEN_META_KEY: token})
        check(
            "a token without the caller's statement of whom it is for is refused",
            refused(outcome, "caller_ref_mismatch", "caller_ref_mismatch"),
            outcome["audit"].get("reason", ""),
        )

        # ── no token: refused, whatever the service identity holds (no fallback) ──
        # The service identity still holds its grant here (set above): it is worth nothing.
        reached_serve = len(runtime.serve.calls)
        outcome = runtime.call({CALLER_REF_META_KEY: {"agentId": "hub", "noUserReason": "system_task"}})
        check(
            "no token, the caller stating 'system_task': refused, and serve is not called",
            outcome["error"]
            and "coa.identity.no_user: " in outcome["text"]
            and len(runtime.serve.calls) == reached_serve
            and (
                outcome["audit"].get("identity"),
                outcome["audit"].get("reason"),
                outcome["audit"].get("no_user_reason"),
            )
            == (None, "user_token_missing", "system_task"),
            json.dumps({"identity": outcome["audit"].get("identity"), "reason": outcome["audit"].get("reason")}),
        )
        outcome = runtime.call(None)
        check(
            "a call without _meta is refused too; its reason on the audit line is not_stated",
            outcome["error"]
            and "coa.identity.no_user: " in outcome["text"]
            and principal not in outcome["text"]
            and NS not in outcome["text"]
            and len(runtime.serve.calls) == reached_serve
            and (outcome["audit"].get("reason"), outcome["audit"].get("no_user_reason"))
            == ("user_token_missing", "not_stated"),
            outcome["text"][:120],
        )
        del runtime.grants[f"sub:{principal}"]
        outcome = runtime.call(None)
        check(
            "without a grant for the service identity the refusal is the same one",
            outcome["error"]
            and "coa.identity.no_user: " in outcome["text"]
            and (outcome["audit"].get("reason"), outcome["audit"].get("no_user_reason"))
            == ("user_token_missing", "not_stated"),
            outcome["text"][:120],
        )

        # ── a disabled user ─────────────────────────────────────────────────
        leaver = person("leaver")
        leaver_tokens = sign_in(leaver)
        leaver_token = refresh(leaver_tokens).json()["access_token"]
        leaver_subject = gate.unverified(leaver_token)[1]["sub"]
        runtime.grants[f"email:{leaver['email']}"] = {"resource_roles": [{"role": "data-analyst", "resourceUID": NS}]}
        before = runtime.call(meta_for(leaver_token, leaver_subject))
        idp_init.set_user_enabled(admin, config, leaver["email"], False)
        within = runtime.call(meta_for(leaver_token, leaver_subject))
        info(
            "inside the minute a confirmation is believed, the disabled user's token still works",
            f"before disabling: error={before['error']}; right after: error={within['error']}",
        )
        runtime.clock.ahead = ACTIVE_CACHE_S + 1
        after = runtime.call(meta_for(leaver_token, leaver_subject))
        check(
            "a disabled user: once the minute is over the token is refused, 14 minutes before it expires",
            not before["error"] and refused(after, "user_inactive", "user_inactive"),
            after["audit"].get("reason", ""),
        )
        check(
            "the identity provider refuses to renew the disabled user's token (the console gets no new one)",
            refresh(leaver_tokens).status_code == 400,
        )
        idp_init.set_user_enabled(admin, config, leaver["email"], True)
        again = runtime.call(meta_for(leaver_token, leaver_subject))
        check(
            "enabled again, the old token stays dead: its session ended with the disabling",
            refused(again, "user_inactive", "user_inactive"),
            again["audit"].get("reason", ""),
        )

        # ── a user who signed out ───────────────────────────────────────────
        runtime.clock.ahead = 0.0
        visitor = person("visitor")
        visitor_tokens = sign_in(visitor)
        visitor_token = refresh(visitor_tokens).json()["access_token"]
        visitor_subject = gate.unverified(visitor_token)[1]["sub"]
        runtime.grants[f"email:{visitor['email']}"] = {"resource_roles": [{"role": "data-analyst", "resourceUID": NS}]}
        before = runtime.call(meta_for(visitor_token, visitor_subject))
        signed_out = requests.post(
            discovery["end_session_endpoint"],
            data={
                "client_id": spec.client_id,
                "client_secret": secret,
                "refresh_token": visitor_tokens["refresh_token"],
            },
            verify=gate.CA_FILE,
            timeout=10,
        )
        runtime.clock.ahead = ACTIVE_CACHE_S + 1
        after = runtime.call(meta_for(visitor_token, visitor_subject))
        check(
            "a user who signed out: once the minute is over the token is refused",
            not before["error"] and signed_out.status_code == 204 and refused(after, "user_inactive", "user_inactive"),
            after["audit"].get("reason", ""),
        )
        runtime.clock.ahead = 0.0

        # ── lifetime: longer than fifteen minutes, and expiry ───────────────
        longer = dataclasses.replace(spec, access_token_lifespan_s=1200)
        idp_init.ensure_login_client(admin, config, longer)
        long_tokens = sign_in(analyst)
        _h, long_claims = gate.unverified(long_tokens["access_token"])
        outcome = runtime.call(meta_for(long_tokens["access_token"], subject))
        check(
            "a login client reconfigured to issue 20-minute tokens: its tokens are refused",
            long_claims["exp"] - long_claims["iat"] == 1200 and refused(outcome, "token_claims", "user_token_claims"),
            f"lifetime_s={long_claims['exp'] - long_claims['iat']} reason={outcome['audit'].get('reason')}",
        )
        short = dataclasses.replace(spec, access_token_lifespan_s=60)
        idp_init.ensure_login_client(admin, config, short)
        short_tokens = sign_in(analyst)
        short_token = short_tokens["access_token"]
        _h, short_claims = gate.unverified(short_token)
        fresh = runtime.call(meta_for(short_token, subject))
        wait_s = short_claims["exp"] + 31 - time.time()
        print(
            f"...  waiting {wait_s:.0f} s for a 60-second token to pass its expiry and the 30-second tolerance",
            flush=True,
        )
        time.sleep(max(wait_s, 0))
        expired = runtime.call(meta_for(short_token, subject))
        check(
            "an expired token is refused (issued for 60 s, used 31 s after its expiry)",
            not fresh["error"] and refused(expired, "token_expired", "user_token_expired"),
            expired["audit"].get("reason", ""),
        )
        idp_init.ensure_login_client(admin, config, spec)

        # ── nothing of any token in the log ─────────────────────────────────
        logged = json.dumps(runtime.logs, default=str)
        leaked = [
            part
            for sample in (token, outsider_token, leaver_token, short_token, own, analyst_tokens["refresh_token"])
            for part in sample.split(".")
            if len(part) > 20 and part in logged
        ]
        check(
            f"no part of any token is in any of the {len(runtime.logs)} log lines of these calls",
            not leaked and "eyJ" not in logged,
            f"{len(leaked)} found",
        )
        check(
            "every call was counted by the gate before anything else", runtime.gate_calls >= 20, str(runtime.gate_calls)
        )
    finally:
        if runtime is not None:
            runtime.close()
        for email in people:
            idp_init.delete_user(admin, config, email)
        idp_init.delete_service_client(admin, config, service_name)
        if other_spec is not None:
            idp_init.delete_login_client(admin, config, other_spec.client_id)
        idp_init.ensure_login_client(admin, config, spec)

    passed = sum(1 for r in RESULTS if r["status"] == "PASS")
    failed = sum(1 for r in RESULTS if r["status"] == "FAIL")
    informational = sum(1 for r in RESULTS if r["status"] == "INFO")
    print(f"-- end user: {passed} passed, {failed} failed, {informational} informational")
    (gate.STATE_DIR / "results-end-user.json").write_text(json.dumps(RESULTS, indent=1))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
