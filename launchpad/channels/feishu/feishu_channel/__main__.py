"""``python -m feishu_channel`` — started by ``launchpad-feishu.service``."""

from __future__ import annotations

import logging
import sys

from . import config
from .channel import Channel
from .feishu import FeishuMessenger, serve
from .launchpad import Launchpad
from .store import Store


def main() -> None:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(name)s %(levelname)s %(message)s")
    settings = config.load()
    channel = Channel(
        app_id=settings.app_id, tenant_key=settings.tenant_key, agent_id=settings.agent_id,
        launchpad=Launchpad(settings.launchpad_url, settings.channel_key),
        store=Store(settings.store, settings.channel_key),
        messenger=FeishuMessenger(settings.app_id, settings.app_secret, settings.domain))
    if not settings.tenant_key:
        logging.getLogger("feishu-channel").warning(
            "no organization is registered for this channel: every message is ignored until "
            "an operator sets it (the organization of an ignored message is logged once)")
    serve(channel, settings.app_id, settings.app_secret, settings.domain)


if __name__ == "__main__":
    main()
