"""The platform's side: the official SDK (``lark-oapi``) on a long connection the process
opens itself, and the two ways it writes — a reply to the message it is answering, and
the one notice to a sender the back end names.

The SDK logs at WARNING: at INFO it writes the long connection's whole address with its
query, at DEBUG the full text of every event (the question, the six digits, the sender).
"""

from __future__ import annotations

import json
import logging
from typing import Any

import lark_oapi as lark
from lark_oapi.api.im.v1 import (
    CreateMessageRequest,
    CreateMessageRequestBody,
    P2ImMessageReceiveV1,
    ReplyMessageRequest,
    ReplyMessageRequestBody,
)

from .channel import Channel, Incoming

log = logging.getLogger("feishu-channel")
SDK_LOG_LEVEL = lark.LogLevel.WARNING


def incoming(data: P2ImMessageReceiveV1) -> Incoming | None:
    """The event as the bot reads it; None for one without the parts it needs."""
    try:
        header, event = data.header, data.event
        message, sender = event.message, event.sender
        text = ""
        if message.message_type == "text":
            content = json.loads(message.content or "{}")
            text = str(content.get("text") or "") if isinstance(content, dict) else ""
        return Incoming(
            app_id=str(header.app_id or ""), header_tenant=str(header.tenant_key or ""),
            sender_tenant=str(sender.tenant_key or ""), sender_type=str(sender.sender_type or ""),
            open_id=str(sender.sender_id.open_id or ""), chat_type=str(message.chat_type or ""),
            message_type=str(message.message_type or ""), message_id=str(message.message_id),
            created_ms=int(message.create_time or 0), text=text)
    except (AttributeError, TypeError, ValueError):
        return None


class FeishuMessenger:
    def __init__(self, app_id: str, app_secret: str, domain: str) -> None:
        self.client = (lark.Client.builder().app_id(app_id).app_secret(app_secret)
                       .domain(domain).log_level(SDK_LOG_LEVEL).build())

    def reply(self, message_id: str, text: str, uuid: str) -> None:
        body = (ReplyMessageRequestBody.builder().msg_type("text").uuid(uuid)
                .content(json.dumps({"text": text}, ensure_ascii=False)).build())
        request = ReplyMessageRequest.builder().message_id(message_id).request_body(body).build()
        response = self.client.im.v1.message.reply(request)
        if not response.success():
            log.warning("a reply to %s was refused by the platform: %s", message_id,
                        response.code)

    def notify(self, open_id: str, text: str, uuid: str) -> None:
        body = (CreateMessageRequestBody.builder().receive_id(open_id).msg_type("text")
                .uuid(uuid).content(json.dumps({"text": text}, ensure_ascii=False)).build())
        request = (CreateMessageRequest.builder().receive_id_type("open_id")
                   .request_body(body).build())
        response = self.client.im.v1.message.create(request)
        if not response.success():
            log.warning("a notice was refused by the platform: %s", response.code)


def serve(channel: Channel, app_id: str, app_secret: str, domain: str) -> None:
    """Open the long connection and take events until the process ends. The SDK connects
    again by itself."""

    def on_message(data: P2ImMessageReceiveV1) -> None:
        event = incoming(data)
        if event is not None:
            channel.on_event(event)

    handler: Any = (lark.EventDispatcherHandler.builder("", "")
                    .register_p2_im_message_receive_v1(on_message).build())
    client = lark.ws.Client(app_id, app_secret, event_handler=handler, domain=domain,
                            log_level=SDK_LOG_LEVEL)
    logging.getLogger("Lark").setLevel(logging.WARNING)
    log.info("connecting to the platform as application %s", app_id)
    client.start()
