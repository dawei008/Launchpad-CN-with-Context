"""What the process is given, and from where.

Not secret (the unit's environment file, written by the operator's command):
``FEISHU_APP_ID``, ``FEISHU_TENANT_KEY`` (empty until an operator sets the organization:
the bot then answers nobody), ``LAUNCHPAD_AGENT_ID``, ``LAUNCHPAD_URL`` (the back end's
loopback address), ``FEISHU_DOMAIN`` (the platform; only a test points it elsewhere).

Secret — handed over by systemd as credentials (``$CREDENTIALS_DIRECTORY``), never in the
environment, a file of this user or an argument: ``app-secret`` (the chat application's,
fetched by a root step before the start) and ``channel-key`` (Launchpad's).

The process calls no cloud API and has no cloud credentials.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from .launchpad import loopback_origin

PLATFORM = "https://open.feishu.cn"


@dataclass(frozen=True)
class Config:
    app_id: str
    tenant_key: str | None
    agent_id: str
    launchpad_url: str
    domain: str
    app_secret: str
    channel_key: str
    store: Path


def _credential(name: str, env: dict[str, str]) -> str:
    directory = env.get("CREDENTIALS_DIRECTORY")
    if not directory:
        raise SystemExit("no CREDENTIALS_DIRECTORY: this process is started by its systemd "
                         "unit, which hands it its two secrets")
    value = (Path(directory) / name).read_text(encoding="utf-8").strip()
    if not value:
        raise SystemExit(f"the credential {name} is empty")
    return value


def load(env: dict[str, str] | None = None) -> Config:
    env = dict(os.environ if env is None else env)
    missing = [name for name in ("FEISHU_APP_ID", "LAUNCHPAD_AGENT_ID", "LAUNCHPAD_URL")
               if not env.get(name)]
    if missing:
        raise SystemExit("missing settings: " + ", ".join(missing))
    state = env.get("STATE_DIRECTORY") or env.get("FEISHU_CHANNEL_STATE")
    if not state:
        raise SystemExit("no STATE_DIRECTORY")
    try:
        url = loopback_origin(env["LAUNCHPAD_URL"])
    except ValueError as error:
        raise SystemExit(str(error)) from None
    return Config(
        app_id=env["FEISHU_APP_ID"], tenant_key=env.get("FEISHU_TENANT_KEY") or None,
        agent_id=env["LAUNCHPAD_AGENT_ID"], launchpad_url=url,
        domain=env.get("FEISHU_DOMAIN") or PLATFORM,
        app_secret=_credential("app-secret", env), channel_key=_credential("channel-key", env),
        store=Path(state.split(":")[0]) / "store.db")
