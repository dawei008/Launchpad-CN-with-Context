"""Process entry point: ``python -m coa_entry``."""

from __future__ import annotations

import asyncio
import logging
import os
import signal

from aiohttp import web

from .accesslog import configure_logging
from .app import MAX_HEADER_BYTES, create_app
from .authorizer import default_lambda_endpoint
from .backends import ssm_reader
from .config import API_AUTH_ENTRY_IAM, load_config
from .downloads import download_s3_client
from .server import listening_socket, start_listener
from .sigv4 import default_agentcore_endpoint, default_credential_source
from .static import S3SiteStore
from .tls import load_tls_context

logger = logging.getLogger("coa_entry")


async def serve() -> None:
    """Run the entry until SIGTERM or SIGINT."""
    config = load_config(os.environ)
    tls_context = load_tls_context(config)
    site_store = (
        S3SiteStore(bucket=config.site_bucket, prefix=config.site_prefix, region=config.region)
        if config.site_bucket
        else None
    )
    credential_source = None

    def credentials():  # noqa: ANN202 - resolved lazily so phase 1 (no runtime yet) needs no signing credentials
        nonlocal credential_source
        if credential_source is None:
            credential_source = default_credential_source()
        return credential_source

    iam_api = config.api_auth == API_AUTH_ENTRY_IAM
    app = create_app(
        config,
        parameter_reader=ssm_reader(config.region),
        credentials=credentials,
        agentcore_endpoint=config.agentcore_endpoint or default_agentcore_endpoint(config.region),
        site_store=site_store,
        lambda_endpoint=(config.lambda_endpoint or default_lambda_endpoint(config.region)) if iam_api else None,
        s3_client=download_s3_client(config.region) if iam_api else None,
    )
    # handler_cancellation: when the client goes away, stop waiting on the upstream and close it.
    runner = web.AppRunner(
        app,
        handler_cancellation=True,
        access_log=None,
        max_line_size=MAX_HEADER_BYTES,
        max_field_size=MAX_HEADER_BYTES,
        keepalive_timeout=config.keepalive_timeout_seconds,
        shutdown_timeout=config.shutdown_timeout_seconds,
    )
    await runner.setup()
    listener = await start_listener(
        runner,
        listening_socket(config.listen_host, config.listen_port),
        ssl_context=tls_context,
        limits=config.limits,
    )
    logger.info(
        "entry_started",
        extra={"fields": {"port": config.listen_port, "tls": tls_context is not None, "origin": config.public_origin}},
    )

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop.set)
    await stop.wait()
    logger.info("entry_stopping")
    await listener.close()
    await runner.shutdown()
    await runner.cleanup()


def main() -> None:
    """Configure logging and run."""
    configure_logging(os.environ.get("ENTRY_LOG_LEVEL", "INFO"))
    asyncio.run(serve())


if __name__ == "__main__":
    main()
