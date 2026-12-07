"""COA's real entry, in front of the identity provider's registration form only.

`env.sh` puts an nginx where COA's entry stands; it forwards the identity provider's two
prefixes and knows nothing about applications for an account. The entry does: it counts the
submissions of the registration form and refuses the login names nobody may apply for
(`coa/entry/src/coa_entry/applications.py`). `applications.py` (this directory's walk) starts
this process and has that nginx hand it the one path the form is submitted to, so that the
walk goes through the product's own screen and not through a copy of its rules.

The application is COA's own (`coa_entry.app.create_app`) with nothing behind it but the
identity provider: no AWS client is ever built (the parameter reader answers "nothing is
registered"), and it listens on loopback without TLS because nginx terminates it.

    COA_ENTRY_PORT, COA_ENTRY_IDP (http://127.0.0.1:<keycloak>), COA_ENTRY_PUBLIC (the
    provider's public origin), COA_ENTRY_PER_ADDRESS / COA_ENTRY_TOTAL (the two bounds)
"""

from __future__ import annotations

import asyncio
import os
import signal

from aiohttp import web
from coa_entry.app import MAX_HEADER_BYTES, create_app
from coa_entry.config import load_config


async def serve() -> None:
    port = os.environ["COA_ENTRY_PORT"]
    config = load_config({
        "ENTRY_PUBLIC_ORIGIN": os.environ["COA_ENTRY_PUBLIC"],
        "AWS_REGION": "cn-northwest-1",
        "ENTRY_LISTEN_HOST": "127.0.0.1",
        "ENTRY_LISTEN_PORT": port,
        "ENTRY_ALLOW_PLAINTEXT": "true",
        "ENTRY_ALLOW_INSECURE_BACKENDS": "true",
        "ENTRY_IDP_ORIGIN": os.environ["COA_ENTRY_IDP"],
        "ENTRY_REGISTRATION_PER_ADDRESS": os.environ.get("COA_ENTRY_PER_ADDRESS", "10"),
        "ENTRY_REGISTRATION_TOTAL": os.environ.get("COA_ENTRY_TOTAL", "60"),
    })

    def no_credentials():
        raise RuntimeError("this entry signs nothing: only the identity provider is behind it")

    app = create_app(
        config,
        parameter_reader=lambda names: {},
        credentials=no_credentials,
        agentcore_endpoint="http://127.0.0.1:9",
    )
    runner = web.AppRunner(app, access_log=None, max_line_size=MAX_HEADER_BYTES,
                           max_field_size=MAX_HEADER_BYTES)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", int(port)).start()
    stop = asyncio.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(signum, stop.set)
    await stop.wait()
    await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(serve())
