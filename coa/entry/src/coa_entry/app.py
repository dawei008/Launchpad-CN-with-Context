"""Assembly of the entry: one catch-all handler that routes on the raw request target."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web

from .accesslog import request_middleware, stamp_request_id
from .agentcore import AgentCoreProxy
from .api_auth import AuthorizedApi
from .api_routes import ApiRouteTable
from .authorizer import AuthorizerClient
from .backends import BackendRegistry, ParameterReader
from .bundled_idp import in_vpc_headers
from .config import API_AUTH_ENTRY_IAM, EntryConfig
from .downloads import Downloads
from .forward import Forwarder
from .proxying import BodyBudget, json_error, note
from .routing import Target, classify
from .sigv4 import CredentialSource
from .static import PublicFiles, SiteMirror, SiteStore, notice
from .tokens import ConfirmationUnavailableError, ConsoleGate, TokenVerifier, UserGate

logger = logging.getLogger(__name__)

MAX_HEADER_BYTES = 16 * 1024
REGISTRY_KEY: web.AppKey[BackendRegistry] = web.AppKey("registry", BackendRegistry)
# The /api/ handler of entry-iam mode, once the app has started (absent in the default mode).
AUTHORIZED_API_KEY: web.AppKey[AuthorizedApi] = web.AppKey("authorized_api", AuthorizedApi)
# The body budgets in use, by name ("agentcore", and "api" in entry-iam mode); filled when the app starts.
BODY_BUDGETS_KEY: web.AppKey[dict[str, BodyBudget]] = web.AppKey("body_budgets", dict)


def create_app(
    config: EntryConfig,
    *,
    parameter_reader: ParameterReader,
    credentials: Callable[[], CredentialSource],
    agentcore_endpoint: str,
    site_store: SiteStore | None = None,
    lambda_endpoint: str | None = None,
    s3_client: Callable[[], Any] | None = None,
    clock: Callable[[], float] = time.time,
    api_user_gate: UserGate | None = None,
) -> web.Application:
    """Build the application. AWS access is injected, so tests run it against local fakes.

    ``api_user_gate`` replaces, for ``/api/`` and ``/files/`` only, the console gate the configuration
    describes (tests of what happens after a user was admitted). A deployment never passes it.
    """
    app = web.Application(middlewares=[request_middleware])
    registry = BackendRegistry(
        reader=parameter_reader,
        prefix=config.ssm_prefix,
        region=config.region,
        ca_certificate_parameter=config.ca_certificate_parameter,
        refresh_seconds=config.backend_refresh_seconds,
        allow_insecure=config.allow_insecure_backends,
        api_auth=config.api_auth == API_AUTH_ENTRY_IAM,
    )
    mirror = (
        SiteMirror(store=site_store, directory=Path(config.site_dir), refresh_seconds=config.site_refresh_seconds)
        if site_store is not None
        else None
    )

    state: dict[str, Callable[[web.Request], Awaitable[web.StreamResponse]]] = {}

    def site_root() -> Path | None:
        if config.site_local_dir:
            return Path(config.site_local_dir)
        return mirror.root if mirror is not None else None

    async def lifecycle(app: web.Application) -> AsyncIterator[None]:
        # No automatic decompression: bodies pass through byte for byte with their Content-Encoding.
        session = aiohttp.ClientSession(
            auto_decompress=False,
            connector=aiohttp.TCPConnector(limit=200, ttl_dns_cache=10),
            skip_auto_headers=("User-Agent", "Accept-Encoding"),
            cookie_jar=aiohttp.DummyCookieJar(),
        )
        # Two rules, one set of signing keys: the MCP endpoint takes a person's own MCP client's ID token; the
        # API, the question service and downloads take the token the console's back end puts on what it forwards.
        mcp_verifier = None
        gate: UserGate | None = None
        if config.oidc_issuer and config.oidc_jwks_uri:
            jwks_uri = config.oidc_jwks_uri

            async def fetch_jwks() -> Mapping[str, Any]:
                timeout = aiohttp.ClientTimeout(total=5)
                async with session.get(jwks_uri, timeout=timeout, allow_redirects=False) as response:
                    response.raise_for_status()
                    return await response.json(content_type=None)

            console_audience = config.oidc_console_audience
            keys = TokenVerifier(
                issuer=config.oidc_issuer,
                audiences=config.oidc_mcp_audiences or [console_audience or ""],
                fetch_jwks=fetch_jwks,
            )
            if config.oidc_mcp_audiences:
                mcp_verifier = keys
            if console_audience:
                # The identity provider's own word on a token: its userinfo endpoint, at the address the
                # deployment gives. 200 says the token is good; 401 that it is not (the bundled provider says
                # so for a disabled account and for a session that ended). With the check switched off the
                # provider is not asked at all, and a token is good until it expires.
                userinfo = config.oidc_userinfo_url or ""
                asked_as = {
                    "Accept": "application/json",
                    **in_vpc_headers(
                        userinfo, config.idp_origin, public_host=config.public_host, public_port=config.public_port
                    ),
                }

                async def confirm(token: str) -> bool:
                    try:
                        async with session.get(
                            userinfo,
                            headers={**asked_as, "Authorization": f"Bearer {token}"},
                            timeout=aiohttp.ClientTimeout(total=5),
                            allow_redirects=False,
                        ) as response:
                            status = response.status
                    except (aiohttp.ClientError, TimeoutError) as exc:
                        raise ConfirmationUnavailableError(type(exc).__name__) from exc
                    if status == 200:
                        return True
                    if status == 401:
                        return False
                    # Anything else is not an answer about the token (a 5xx, a redirect, a 403): not "good".
                    raise ConfirmationUnavailableError(f"HTTP {status}")

                gate = ConsoleGate(
                    verifier=keys,
                    audience=console_audience,
                    authorized_parties=config.oidc_console_authorized_parties,
                    addresses=config.oidc_console_addresses,
                    confirm=confirm if config.oidc_online_check else None,
                )
                if not config.oidc_online_check:
                    logger.warning(
                        "console_token_online_check_off",
                        extra={"fields": {"consequence": "a disabled account's token is good until it expires"}},
                    )

        forwarder = Forwarder(config=config, registry=registry, session=session)
        agentcore = AgentCoreProxy(
            config=config,
            registry=registry,
            verifier=mcp_verifier,
            user_gate=gate,
            credentials=credentials,
            endpoint=agentcore_endpoint,
            session=session,
        )
        app[BODY_BUDGETS_KEY]["agentcore"] = agentcore.body_budget
        public_files = PublicFiles(root=site_root, registry=registry)
        authorized_api: AuthorizedApi | None = None
        downloads: Downloads | None = None
        if config.api_auth == API_AUTH_ENTRY_IAM:
            if lambda_endpoint is None or s3_client is None:
                raise RuntimeError("entry-iam mode needs a Lambda endpoint and an S3 client")
            authorizer = AuthorizerClient(
                session=session,
                credentials=credentials,
                endpoint=lambda_endpoint,
                region=config.region,
                timeout_seconds=config.authorizer_timeout_seconds,
            )
            authorized_api = AuthorizedApi(
                config=config,
                registry=registry,
                session=session,
                credentials=credentials,
                authorizer=authorizer,
                routes=ApiRouteTable.load(),
                user_gate=api_user_gate or gate,
            )
            app[BODY_BUDGETS_KEY]["api"] = authorized_api.body_budget
            app[AUTHORIZED_API_KEY] = authorized_api
            downloads = Downloads(
                config=config,
                registry=registry,
                authorizer=authorizer,
                s3_client=s3_client,
                clock=clock,
                user_gate=api_user_gate or gate,
            )

        async def dispatch(request: web.Request) -> web.StreamResponse:
            route = classify(request.raw_path)
            note(request, route=route.target.value)
            match route.target:
                case Target.HEALTH:
                    if request.method not in ("GET", "HEAD"):
                        return json_error(405, "Method not allowed.", headers={"Allow": "GET, HEAD"})
                    return web.json_response({"status": "ok"}, headers={"Cache-Control": "no-store"})
                case Target.API:
                    if authorized_api is not None:
                        return await authorized_api.handle(request, route.upstream_target)
                    return await forwarder.api(request, route.upstream_target)
                case Target.FILES:
                    if downloads is None:
                        return json_error(404, "Not found.")  # the prefix is reserved; nothing is served in this mode
                    return await downloads.handle(request, route.upstream_target)
                case Target.IDP if config.idp_origin is None:
                    # No identity provider is deployed with this entry: its paths do not exist here.
                    return json_error(404, "Not found.")
                case Target.IDP:
                    return await forwarder.idp(request, route.upstream_target)
                case Target.AGENTCORE_SERVE:
                    return await agentcore.handle(request, mcp=False)
                case Target.AGENTCORE_MCP:
                    return await agentcore.handle(request, mcp=True)
                case Target.NOTICE:
                    return notice(request)
                case Target.PUBLIC_FILE:
                    return await public_files.handle(request, route.path)
                case Target.BAD_REQUEST:
                    note(request, refused=route.reason)
                    return json_error(400, "Bad request.")
                case _:
                    return json_error(404, "Not found.")

        state["dispatch"] = dispatch
        await registry.refresh()
        tasks = [asyncio.create_task(_after(config.backend_refresh_seconds, registry.run))]
        if downloads is not None:
            # Once now, so that a store that is ready is served from the first request; then periodically.
            await downloads.self_test()
            tasks.append(asyncio.create_task(_after(downloads.next_self_test_delay(), downloads.run)))
        if mirror is not None:
            await mirror.refresh()
            tasks.append(asyncio.create_task(_after(config.site_refresh_seconds, mirror.run)))
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            if authorized_api is not None:
                # Before the session goes: writes still going on without their client need it to finish.
                await authorized_api.finish_detached(config.api_detached_drain_seconds)
            await session.close()

    @web.middleware
    async def route_everything(request: web.Request, handler: object) -> web.StreamResponse:
        # Routing is the entry's own (routing.classify on the raw target), for every request: aiohttp's router
        # is not consulted, so a target its patterns would not match still gets the entry's answer.
        return await state["dispatch"](request)

    app.middlewares.append(route_everything)
    app.cleanup_ctx.append(lifecycle)
    app.on_response_prepare.append(stamp_request_id)
    app[REGISTRY_KEY] = registry
    app[BODY_BUDGETS_KEY] = {}
    return app


async def _after(delay: float, run: Callable[[], Any]) -> None:
    await asyncio.sleep(delay)
    await run()
