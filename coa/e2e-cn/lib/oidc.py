"""OIDC helpers for clients outside the web app (the external MCP client, API checks).

Authorization Code + PKCE, the same flow the product's MCP proxy uses
(packages/mcp-proxy/src/auth.ts): redirect http://localhost:9876/oauth/callback, scopes
openid email profile, public client. The browser step is driven by Playwright; the
redirect to localhost is read from the browser's own request, so no local listener is opened.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import secrets
import time
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

import httpx

from . import auth, tls

REDIRECT = "http://localhost:9876/oauth/callback"


def runtime_config(cfg) -> dict:
    """The web app's own runtime-config.json: issuer, client id, endpoints."""
    r = httpx.get(cfg.base_url + "/runtime-config.json", verify=tls.httpx_verify(cfg), timeout=30)
    r.raise_for_status()
    return r.json()


def console_problem(cfg) -> str | None:
    """Why the browser-driven items cannot be driven at ``cfg.browser_url``; None when they can.

    The data pages are part of the Launchpad console. They work at an address that serves the
    console's application AND what the pages read there: ``/runtime-config.json`` naming the
    realm of this deployment and the pages' endpoints as paths on that address (the console's
    host provides it, and forwards those paths to COA's entry). The COA entry itself serves a notice at its root.
    Asked once per run, before the browser opens, so that nine items do not each wait out
    their timeouts on pages that cannot work.
    """
    where = cfg.browser_url
    verify = tls.httpx_verify(cfg) if where.startswith("https://") else True
    try:
        root = httpx.get(where + "/", verify=verify, timeout=30)
        config = httpx.get(where + "/runtime-config.json", verify=verify, timeout=30)
    except Exception as error:  # noqa: BLE001 - whatever stopped the question, there is no console to drive
        return f"{where} could not be read ({type(error).__name__}: {str(error)[:200]})"
    if root.status_code != 200 or "<script" not in root.text.lower():
        return (
            f"the root page of {where} is not the console's application (status {root.status_code}): "
            "the data pages are in the Launchpad console; give its address as --console-url"
        )
    try:
        said = config.json() if config.status_code == 200 else None
    except ValueError:
        said = None
    if not isinstance(said, dict):
        return (
            f"{where} does not serve /runtime-config.json (status {config.status_code}): the console's host "
            "has to provide it for the data pages, and forward their API paths to COA's entry"
        )
    if str(said.get("authority") or "").rstrip("/") != cfg.idp_realm_url:
        return f"{where}/runtime-config.json names the issuer {said.get('authority')!r}, not {cfg.idp_realm_url}"
    for key in ("apiEndpoint", "agentCoreEndpoint"):
        # The pages only ever call their own address: an endpoint anywhere else is not theirs.
        if not str(said.get(key) or "").startswith("/"):
            return f"{where}/runtime-config.json names {key} {said.get(key)!r}, not a path on the console's address"
    return None


def console_endpoints(cfg) -> dict:
    """What the data pages are told at the console's address: the API and the question-answering
    endpoint, as paths on the console (its host forwards them to COA's entry once the console's
    back end has vouched for the session)."""
    verify = tls.httpx_verify(cfg) if cfg.browser_url.startswith("https://") else True
    said = httpx.get(cfg.browser_url + "/runtime-config.json", verify=verify, timeout=30).json()
    api = urljoin(cfg.browser_url + "/", said.get("apiEndpoint") or "/api/coa/data")
    serve = urljoin(cfg.browser_url + "/", said.get("agentCoreEndpoint") or "/api/coa/agentcore/serve/")
    return {"api": api if api.endswith("/") else api + "/", "serve": serve, "config": said}


def endpoints(cfg, rc: dict | None = None) -> dict:
    """Issuer, client ids, API base and MCP URL: environment first, else runtime-config.json."""
    rc = rc if rc is not None else runtime_config(cfg)
    issuer = cfg.oidc_issuer or rc.get("authority")
    api = cfg.api_url or rc.get("apiEndpoint") or "/api/"
    api = urljoin(cfg.base_url + "/", api)
    mcp = cfg.mcp_url or rc.get("mcpEndpoint")
    mcp = urljoin(cfg.base_url + "/", mcp) if mcp else cfg.base_url + "/agentcore/mcp/"
    serve = urljoin(cfg.base_url + "/", rc.get("agentCoreEndpoint") or "/agentcore/serve/")
    # The external MCP client's id is not in the entry's runtime-config: its `clientId` is the
    # audience of the token the console's back end forwards, which is no client of the realm
    # ("Client not found"). The runner reads the id from the deployment's parameter.
    client = cfg.mcp_client_id or cfg.oidc_client_id
    return {
        "serve": serve,
        "issuer": issuer,
        "api": api if api.endswith("/") else api + "/",
        "mcp": mcp,
        "mcp_client_id": client,
        "region": rc.get("region"),
        "version": rc.get("version"),
        # Written only while the history is behind its switch; absent once the switch is fixed to on.
        "query_trace_history_flag": rc.get("queryTraceHistoryEnabled"),
    }


def discover(cfg, issuer: str) -> dict:
    # The issuer is the entry itself (same certificate handling); an issuer anywhere else is
    # refused by the runner before this is reached, and would get the system trust store.
    same_origin = urlsplit(issuer).netloc == urlsplit(cfg.base_url).netloc
    r = httpx.get(
        issuer.rstrip("/") + "/.well-known/openid-configuration",
        verify=tls.httpx_verify(cfg) if same_origin else True,
        timeout=30,
    )
    r.raise_for_status()
    return r.json()


def pkce_login(new_context, cfg, issuer: str, client_id: str, user: str, password: str, new_password=None) -> dict:
    """Returns the token response ({id_token, access_token, ...}) for user at client_id.

    The key "password_changed" is added: whether the realm asked for a new password on the way."""
    conf = discover(cfg, issuer)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    url = (
        conf["authorization_endpoint"]
        + "?"
        + urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": REDIRECT,
                "scope": "openid email profile",
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
    )
    ctx = new_context()
    got: dict = {}

    def on_request(request):
        # The redirect to the loopback address carries the code. Nothing listens there:
        # the browser's failed navigation is expected, the URL is all that is needed.
        if request.url.startswith(REDIRECT) and not got:
            got.update({k: v[0] for k, v in parse_qs(urlsplit(request.url).query).items()})

    try:
        page = ctx.new_page()
        page.on("request", on_request)
        page.goto(url)
        changed = False
        with contextlib.suppress(Exception):  # the last navigation ends on the unreachable loopback URL
            changed = auth.fill_idp_form(page, cfg, user, password, new_password)
        end = time.time() + 60
        while not got and time.time() < end:
            page.wait_for_timeout(250)
        if not got:
            where = page.url.split("?")[0]
            said = " ".join(page.locator("body").inner_text().split())[:300]
            raise RuntimeError(f"sign-in did not reach the callback; page {where} shows: {said}")
    finally:
        ctx.close()
    if got.get("state") != state or "code" not in got:
        raise RuntimeError(f"authorization failed: {got.get('error', 'no code')} {got.get('error_description', '')}")
    same_origin = urlsplit(conf["token_endpoint"]).netloc == urlsplit(cfg.base_url).netloc
    r = httpx.post(
        conf["token_endpoint"],
        data={
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": got["code"],
            "redirect_uri": REDIRECT,
            "code_verifier": verifier,
        },
        verify=tls.httpx_verify(cfg) if same_origin else True,
        timeout=30,
    )
    if r.status_code != 200:
        raise RuntimeError(f"token endpoint answered {r.status_code}: {r.text[:300]}")
    return {**r.json(), "password_changed": changed}


def claims(jwt: str) -> dict:
    """Unverified payload of a JWT, for evidence (issuer, audience, groups, expiry)."""
    part = jwt.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))


def safe_claims(jwt: str) -> dict:
    c = claims(jwt)
    keep = ("iss", "aud", "azp", "exp", "iat", "groups", "email_verified")
    return {k: c[k] for k in keep if k in c}
